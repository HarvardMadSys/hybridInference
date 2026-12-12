# Routing Internals

If you're changing the routing code, start here. This page shows where each
routing layer lives, how a router hands a request to the code that executes
it, what a router must do with endpoint health, and how to add a routing
strategy of your own. To choose and configure a router for a model, see
[Routing](../operator/routing.md) in the operator guide.

## Where the code lives

Routing has four layers, all under `apps/backend/routing/`:

| Layer | Code | Responsibility |
|---|---|---|
| Deployment-wide weight strategy | `manager.py` + `strategies/weight.py` | Reads the routing file and rewrites each model's per-route weights from a local/remote split. Optional. |
| Per-model router selection | `model_router_registry.py` + `strategies/__init__.py` | Maps each model id to a `RouterProtocol` implementation, chosen by that model's `router:` field. |
| Routing | `routers.py` (`FixedRouter`), `routewise/`, `hybrid.py` (`HybridRouter`), `nimbus.py` (`NimbusRouter`) | Chooses the endpoint for a request, admits it against capacity, walks the fallback order, and records endpoint health. |
| Execution | `backends.py` (public re-exports), `backends_contract.py`, `backends_leaf.py`, `backends_tree.py`, `backends_domains.py`, `backends_routewise.py` + `dispatch.py` | Runs the one endpoint the router already chose, or delegates the request to a pool that chooses inside its own declared range. |

The features the operator guide describes live here:

| Feature | Code |
|---|---|
| [Session affinity](../operator/routing.md#session-affinity) | `AFFINITY_TTL_SECONDS` in `routers.py`; the caller key comes from `derive_affinity_key()` in `apps/backend/serving/utils/request_ip.py` |
| [Prefill-aware selection](../operator/routing.md#prefill-aware-selection) | `prefill_load.py`, including `estimate_prefill_tokens`, the estimate behind the max offload input |
| [Queue-wait offload](../operator/routing.md#queue-wait-offload) | `offload.py`; the first-token wait is in `engine_wait.py` |
| [Engine queue limit](../operator/routing.md#engine-queue-limit) | `EngineHold` in `apps/backend/serving/adapters/upstream_limiter.py` |
| [Reserved provider keys](../operator/routing.md#reserving-upstream-keys-for-a-tier) | `KeyPool` in `apps/backend/serving/adapters/key_pool.py` |
| Endpoint ids | `registry._make_provider_id` |
| The `_routing` block and attempt errors | `routing_chunk()` and `attempt_error()` in `telemetry.py` |

## Router types and execution boundaries

At startup, `apps/backend/serving/servers/bootstrap.py` registers the catalog
into one shared `FixedRouter`, applies the optional `RoutingManager`, and
builds a `ModelRouterRegistry` over the same route table. It builds every
model's router at boot, so a bad strategy name or `router_params:` fails at
startup rather than on the first request. The current design is in the
[composable routing design record](https://github.com/HarvardMadSys/hybridInference/blob/dev/docs/agents/specs/2026-09-14-composable-hybrid-routing-design.zh.md).

![FixedRouter, RouteWiseRouter, HybridRouter and NimbusRouter implement RouterProtocol. Fixed and RouteWise execute a chosen endpoint through LeafBackend, which calls one Adapter. HybridRouter selects no endpoint of its own and delegates to the RoutingBackend pool contract, which TreeBackend implements by holding a scoped router. NimbusRouter delegates to the same contract. GreedyRouter is dashed because it does not exist yet.](images/routing-contracts.svg)

*Router contracts. Dashed boxes and edges are not built yet.*

The routers relate to each other like this:

- **`FixedRouter` and `RouteWiseRouter`** are peer implementations of
  `RouterProtocol`, and a future Greedy router belongs beside them. Each owns
  its own selection, admission, retries and feedback. Once a router picks an
  endpoint, it executes it through a `LeafBackend`, which calls that one
  adapter with the adapter's own signature.
- **`HybridRouter`** selects nothing itself. It hands each attempt to a pool, a
  `TreeBackend` that holds a scoped router (which can be RouteWise).
- **`NimbusRouter`** ([Nimbus admission](../operator/routing.md#nimbus-admission))
  uses the shared `FixedRouter` to reach its admission routes, and delegates
  cloud selection to a `RouteWiseRouter` scoped to that model's provider APIs.

### Leaves, pools, and dispatch instructions

A router binds its choice in an `EndpointBinding`: the endpoint id, model,
pool, a diagnostic `generation` and the adapter itself. Execution never looks
the target up again, so an admin route edit can't redirect a request in
flight. Each hedge leg gets its own leaf, and RouteWise refuses a binding whose
adapter has been replaced before it reserves capacity.

The router that chose the endpoint keeps all the accounting: the admission
claim, the prefill lease, retry and hedge bookkeeping, `_routing` metadata and
the feedback to `record_observation()`. A leaf keeps no second copy, because a
second copy would count everything twice.

A pool takes one of two instructions (`apps/backend/routing/dispatch.py`):

| Instruction | Permission | Pool behavior |
|---|---|---|
| `ExecuteEndpoint(binding)` | Execute exactly the bound endpoint. | `TreeBackend` accepts a binding within its model and endpoint scope. The child router admits that target and executes it through a leaf, with re-selection and fallback disabled. |
| `DelegatePool(pool_id)` | Select inside the named pool. | `TreeBackend` delegates selection, admission, retries, and hedging to its scoped router. |

`check_dispatch()` refuses a wrong pool, an excluded model or an out-of-scope
binding before any upstream I/O. That's a composition error: there's no
fallback and no provider failure. A leaf can't carry out `DelegatePool`.

Pools keep their child router inside its range:

- `LocalBackend` and `FixedCloudBackend` narrow
  `RoutingRequestOptions.endpoint_scope` before calling the shared router.
- `RouteWiseCloudBackend` binds a `RouteScopeView` (`route_scope.py`) that
  keeps the child's selection, retries, hedges and probes in range.
- An empty scope intersection is refused, never treated as unrestricted.

A pool with no capacity raises `TargetUnavailableError`, and `HybridRouter`
tries the next attempt. If every attempt is refused before reaching an
upstream, the request gets 503 (as an SSE error once headers are sent).

### Hybrid composition

The hybrid composition is an opt-in, experimental `HybridRouter` for a `fixed`
model with both local and cloud candidates:

```yaml
router: fixed
router_params:
  hybrid_composition: true
```

Without both kinds of candidate, the model keeps the shared `FixedRouter`, and
pinned requests (`X-Route-Pin`, the admin playground) always use it. "Local"
means what it means for outbound admission: a route's resolved
`deployment_type` (`self_hosted` vs `provider_api`). A composition root can
instead pass `local_scope` or `local_ownership` to
`apps/backend/serving/servers/hybrid_composition.py`.

![HybridRouter and FixedPolicy dispatch through LocalBackend or FixedCloudBackend. Both scoped TreeBackend wrappers hold one shared FixedRouter, which executes the selected endpoint through its own LeafBackend and Adapter.](images/routing-fixed-composition.svg)

*Fixed composition: two scoped pools, one shared FixedRouter.*

`HybridRouter` plans attempts with `FixedPolicy`. The primary attempt is a
`DelegatePool`, so the pool may choose inside its scope. Every planned fallback
is an `ExecuteEndpoint`, so the child router can't reorder the plan. The
composition isn't the default yet: its affinity updates, its re-selection
after a refused primary claim and its fallback circuit timing aren't proven
equivalent to `FixedRouter`
([#1457](https://github.com/HarvardMadSys/hybridInference/issues/1457)).

A planned extension puts a Greedy router in front, owning local admission, with
a cloud-scoped RouteWise under a `TreeBackend` choosing among cloud endpoints.
The pool side exists (`backends_tree.py`, and the transitional
`RouteWiseCloudBackend` in `backends_routewise.py`), and
`HybridFixedRouterFactory` accepts a `cloud_backend` builder, but no
configuration reaches it: `GreedyRouter` isn't registered. `NimbusRouter` is
registered, and builds its own two pools instead of using this composition.
Separate scopes don't divide physical capacity; sharing quota or concurrency
across router instances isn't implemented (#1457).

## Endpoint health and routing metadata

All routers in a process share one `EndpointHealthRegistry`
([Endpoint health and circuit breaking](../operator/routing.md#endpoint-health-and-circuit-breaking)
describes its behavior). A router uses it in two steps:

1. `allow_request(endpoint_id)` is a pure predicate. Ask it of every
   candidate.
2. `begin_dispatch(endpoint_id)` is the commit. Call it once, for the endpoint
   you chose. It returns a `DispatchClaim`, or `None` when the endpoint can't
   take the request.

Release the claim with `end_dispatch(claim)` in a `finally`, as you release the
prefill lease. Only that claim frees a half-open test slot, and it expires
after `CIRCUIT_COOLDOWN_SECONDS` if never released.

A successful response carries a `_routing` block so the serving layer can
attribute the request. A stream carries it in a synthetic chunk built by
`routing_chunk()` in `apps/backend/routing/telemetry.py`, which the
completions router strips before the client sees it. Each failed attempt's
`error` goes through `attempt_error()` in the same module, which keeps it to at
most 500 characters, without URLs or secrets.

## Adding a routing strategy

A strategy is a class that satisfies `RouterProtocol`, registered under a name
that a model's `router:` field can select. The steps below build a complete
round-robin strategy.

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

`RoutingRequestOptions` carries controls that belong to the router and must
never reach a provider adapter:

- `pin_provider`: a hard pin that disables fallback;
- `preferred_endpoint_id`: mandatory only with `require_target`;
- `endpoint_scope`, `allow_fallback`, `bound_endpoint` and
  `required_modalities`;
- `affinity`: whether to follow and update the caller's pin.

`RoutingObservation` (`routers.py`) reports a completed request: endpoint id,
TTFT, total latency, token counts, success, `status_code` for a failure,
`uncharged` for a failure no endpoint is charged with, and the
`strategy_metadata` the strategy filled in.

A stateless strategy can ignore it. A learning one should take only what the
attempt shows about its endpoint, as RouteWise does:

- it measures time to first content from the attempt's own dispatch, and
  ignores total latency;
- it leaves client errors (a 4xx other than 408, 429, 401 and 407) and
  uncharged failures out of its latency profiles. An uncharged failure means
  the gateway refused the attempt before sending it, so RouteWise re-solves
  over the other candidates.

Two capabilities are optional:

- `RouteTableRefreshable`: implement `refresh_route_table()` if your router
  derives state from the route table; `ModelRouterRegistry.refresh_route_tables()`
  calls it after an admin route change.
- `ManagedRouter` (`routers.py`): implement `async start()` / `async stop()`
  if your router owns background tasks. Bootstrap drives their lifecycle.

### 2. Get the routes

The registry builds your router, then calls `attach_route_table(route_table)`
on it. A router without that method sees no routes at all. The object it
passes satisfies `RouteTableView` (`apps/backend/routing/route_table.py`):

```python
def iter_effective_routes(self) -> tuple[EffectiveRoute, ...]: ...
def canonical_id(self, model_id: str) -> str: ...
```

Each `EffectiveRoute` is a frozen `(route_key, canonical_model_id, adapters)`
triple, where `adapters` holds `(adapter, weight)` pairs with weight overrides
and provider disables already applied. Take a snapshot; don't hold a lock
across a dispatch.

### 3. Write the strategy module

Strategies live in `apps/backend/routing/strategies/`, one module each. A
module exports a router class and a Pydantic params model. Here's the complete
round-robin strategy, saved as `apps/backend/routing/strategies/round_robin.py`:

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

The parts worth copying into your own strategy:

- **`extra="forbid"` on the params model**, so a typo in `router_params:`
  fails at boot instead of quietly falling back to a default.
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

Registration happens as a side effect of importing the module. Import it at
the *bottom* of `apps/backend/routing/strategies/__init__.py`, beside the
existing imports. Strategy modules import `routing.routers` at their top, so an
import at the top of this file would create a cycle:

```python
from routing.strategies import fixed  # noqa: F401
from routing.strategies import round_robin  # noqa: F401
```

If your strategy needs an optional package, guard the import and call
`register_missing_strategy(name, reason)` in the `except ImportError:` branch,
as `routewise` does. Then selecting the strategy without the package fails
configuration validation with your message, instead of breaking the backend's
import.

### 5. Select it

Select it per model, in the model registry:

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

Or select it for the whole deployment, in the routing file:

```json
{
  "default_router": "round_robin"
}
```

`RoutingManager.apply()` rewrites weights only when the effective
`default_router` is `fixed`. With any other default, each model's `route:`
weights stay as written.

### 6. Test it

Add your class to `tests/unit/routing/test_router_contract.py`, the contract
every serving router must satisfy. `test_strategies.py` covers registration,
params validation and the dependency check. `isinstance(router, RouterProtocol)`
works because the protocol is `@runtime_checkable`.

```bash
uv run pytest tests/unit/routing -q
```
