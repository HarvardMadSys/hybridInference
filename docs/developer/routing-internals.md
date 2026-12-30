# Routing Internals

How the routing code is built. To choose and configure a router for a model,
see [Routing](../operator/routing.md) in the operator guide.

## Where the code lives

Routing has four layers, all under `apps/backend/routing/`:

| Layer | Code | Responsibility |
|---|---|---|
| Deployment-wide weight strategy | `manager.py` + `strategies/weight.py` | Reads `ROUTING_POLICY` and rewrites each model's per-route weights from a local/remote split. Optional. |
| Per-model router selection | `model_router_registry.py` + `strategies/__init__.py` | Maps each model id to a `RouterProtocol` implementation, chosen by that model's `router:` field. |
| Routing | `routers.py` (`FixedRouter`), `routewise/`, `hybrid.py` (`HybridRouter`), `nimbus.py` (`NimbusRouter`) | Chooses the endpoint for a request, admits it against capacity, walks the fallback order, and records endpoint health. |
| Execution | `backends.py` (public re-exports), `backends_contract.py`, `backends_leaf.py`, `backends_tree.py`, `backends_domains.py`, `backends_routewise.py` + `dispatch.py` | Runs the one endpoint the router already chose, or delegates the request to a pool that chooses inside its own declared range. |

Runtime publication and lifecycle live beside them in
`apps/backend/serving/routing_runtime/`: `bundle.py` (`LiveRoutingTable`,
`PublishedModelBundle`), `compiler.py` and `reconciler.py` (startup and live
Admin/sync compilation), `checkout.py` (reference-counted request and shadow
leases), `view.py` (read-only catalog and lookup views), and `reasoning.py`
(compiled per-model reasoning policies).

The operator guide's features live here:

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
and optional `RoutingManager` weights as immutable startup seed inputs, then
compiles and publishes each model's `PublishedModelBundle` into
`LiveRoutingTable` (`apps/backend/serving/routing_runtime/`), the sole runtime
routing source of truth. Each bundle carries its own router (built via
`ModelRouterRegistry`), pin router, and `FixedRouter` `route_table`; live
requests and read-only lookups never execute from a shared mutable table. A
model with a bad strategy name or `router_params:` is skipped then and logged;
the others serve. At shutdown, `bootstrap.shutdown()` pauses active router
maintenance, drains in-flight bundle leases (or aborts remaining streams within
a bounded grace window) while request loggers and spend ledgers stay open,
flushes queued logs, spend counters and detached persistence writes, and then
retires idle routers and closes their adapters before closing database pools.
The
[composable routing design record](https://github.com/HarvardMadSys/hybridInference/blob/dev/docs/agents/specs/2026-09-14-composable-hybrid-routing-design.zh.md)
has the current design.

![FixedRouter, RouteWiseRouter, HybridRouter and NimbusRouter implement RouterProtocol. Fixed and RouteWise execute through LeafBackend, which calls one Adapter. HybridRouter and NimbusRouter delegate to the RoutingBackend pool contract, which TreeBackend implements with a scoped router. GreedyRouter is dashed: it doesn't exist yet.](images/routing-contracts.svg)

*Router contracts. Dashed boxes and edges are not built yet.*

- `FixedRouter` and `RouteWiseRouter`, and a future Greedy router, are peer
  `RouterProtocol` implementations. Each owns its selection, admission,
  retries and feedback, and executes its chosen endpoint through a
  `LeafBackend`, which calls that one adapter with the adapter's own signature.
- `HybridRouter` selects nothing. It hands each attempt to a pool, a
  `TreeBackend` with a scoped router (possibly RouteWise).
- `NimbusRouter` ([Nimbus admission](../operator/routing.md#nimbus-admission))
  uses the bundle's `FixedRouter` (and its own `route_table`) for local
  admission routes. When `router_params.routewise` is absent or `null`,
  `FixedCloudBackend` uses that same `FixedRouter` for weighted `on_demand`
  cloud routes without creating a RouteWise instance. Any settings object,
  including `{}`, selects `RouteWiseCloudBackend`. Nimbus then manages a
  `RouteWiseRouter` scoped to the model's cloud routes for `quota` and
  `concurrency` accounting, hedging, probes and per-model RouteWise settings.

### Live Nimbus routes

A model edited in **Routing → Routes** keeps its cloud policy in
`model_router_strategy:<id>` as `fixed` or `routewise`. The gateway stores
local routes and cloud timing settings separately in `nimbus_model_routes`,
and process settings in `nimbus_managed_instances`. A binding change updates
the settings and the affected model's routing revision in one transaction.

Only workers that understand the local routes take leases for them, through
`apps/backend/serving/adapters/nimbus_lease.py`.
Older workers read the cloud policy and cloud candidates during a rollout.
Keep local destinations out of `provider_route_candidates`. An older worker
can ignore unfamiliar capability fields and send requests directly to a
candidate without asking Nimbus.

### Leaves, pools, and dispatch instructions

A router records its choice in an `EndpointBinding` (endpoint id, model, pool,
a diagnostic `generation`, the adapter). Execution never looks the target up
again, so an admin route edit can't redirect a request in flight. Each hedge
leg gets its own leaf, and RouteWise refuses a binding whose adapter was
replaced before it reserves capacity. The choosing router keeps all the
accounting (admission claim, prefill lease, retry and hedge bookkeeping,
`_routing` metadata, `record_observation()` feedback); a copy in the leaf would
count everything twice.

A pool takes one of two instructions from `apps/backend/routing/dispatch.py`:

| Instruction | Permission | Pool behavior |
|---|---|---|
| `ExecuteEndpoint(binding)` | Execute exactly the bound endpoint. | `TreeBackend` accepts a binding within its model and endpoint scope. The child router admits that target and executes it through a leaf, with re-selection and fallback disabled. |
| `DelegatePool(pool_id)` | Select inside the named pool. | `TreeBackend` delegates selection, admission, retries, and hedging to its scoped router. |

`check_dispatch()` refuses a wrong pool, an excluded model or an out-of-scope
binding before any upstream I/O, as a composition error: no fallback, no
provider failure. A leaf can't carry out `DelegatePool`.

Pools keep their child router in range: `LocalBackend` and `FixedCloudBackend`
narrow `RoutingRequestOptions.endpoint_scope`, and `RouteWiseCloudBackend`
binds a `RouteScopeView` (`route_scope.py`) over selection, retries, hedges and
probes. An empty scope intersection is refused, never treated as unrestricted.
A pool with no capacity raises `TargetUnavailableError` and `HybridRouter`
tries the next attempt. If all are refused before reaching an upstream, the
request gets 503 (an SSE error once headers are sent).

### Hybrid composition

`HybridRouter` is an opt-in, experimental composition for a `fixed` model with
both local and cloud candidates:

```yaml
router: fixed
router_params:
  hybrid_composition: true
```

Otherwise the model's bundle uses a plain `FixedRouter` over its own
`route_table`, as its `pin_router` always does for pinned requests
(`X-Route-Pin`, the admin playground). "Local" means what it means
for outbound admission: the route's resolved `deployment_type` (`self_hosted`
or `provider_api`), unless a composition root passes `local_scope` or
`local_ownership` to `apps/backend/serving/servers/hybrid_composition.py`.

![HybridRouter and FixedPolicy dispatch through LocalBackend or FixedCloudBackend. Both scoped TreeBackend wrappers hold one bundle-scoped FixedRouter, which executes the selected endpoint through its own LeafBackend and Adapter.](images/routing-fixed-composition.svg)

*Fixed composition: two scoped pools, one bundle-scoped FixedRouter.*

`FixedPolicy` plans the attempts. The primary is a `DelegatePool`, so the pool
chooses inside its scope; every fallback is an `ExecuteEndpoint`, so the child
router can't reorder the plan. It isn't the default yet because its affinity
updates, re-selection after a refused primary claim and fallback circuit timing
aren't proven equivalent to `FixedRouter`
([#1457](https://github.com/HarvardMadSys/hybridInference/issues/1457)).

Planned: a Greedy router in front owning local admission, with a cloud-scoped
RouteWise under a `TreeBackend`. The pool side exists (`backends_tree.py`; the
transitional `RouteWiseCloudBackend` in `backends_routewise.py`) and
`HybridFixedRouterFactory` accepts a `cloud_backend` builder, but no
configuration reaches it until `GreedyRouter` is registered. `NimbusRouter`
builds its own two pools instead. Scopes don't divide physical capacity, and
quota and concurrency aren't shared across router instances (#1457).

## Endpoint health and routing metadata

All routers in a process share one `EndpointHealthRegistry`
([Endpoint health and circuit breaking](../operator/routing.md#endpoint-health-and-circuit-breaking)).
Use it in two steps:

1. Ask `allow_request(endpoint_id)`, a pure predicate, of every candidate.
2. Call `begin_dispatch(endpoint_id)` once, for the endpoint you chose. It
   returns a `DispatchClaim`, or `None` if the endpoint can't take the request.

Release the claim with `end_dispatch(claim)` in a `finally`, like the prefill
lease. Only that frees a half-open test slot; an unreleased claim expires after
`CIRCUIT_COOLDOWN_SECONDS`.

A successful response carries a `_routing` block for attribution; a stream
carries it in a synthetic chunk from `routing_chunk()`
(`apps/backend/routing/telemetry.py`) that the completions router strips.
`attempt_error()` there cuts each failed attempt's `error` to 500 characters
and removes URLs and secrets.

## Adding a routing strategy

A strategy is a class that satisfies `RouterProtocol`, registered under a name
a model's `router:` field selects. These steps build a round-robin strategy.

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

`RoutingRequestOptions` holds router controls that must never reach a provider
adapter:

- `pin_provider`: a hard pin that disables fallback;
- `preferred_endpoint_id`: mandatory only with `require_target`;
- `endpoint_scope`, `allow_fallback`, `bound_endpoint` and
  `required_modalities`;
- `affinity`: whether to follow and update the caller's pin.

`RoutingObservation` (`routers.py`) reports a finished request: endpoint id,
TTFT, total latency, token counts, success, `status_code` and `uncharged` (no
endpoint is charged) for a failure, and `strategy_metadata`. A learning
strategy should use only what the attempt shows about its endpoint. RouteWise
times first content from the attempt's own dispatch, ignores total latency,
and keeps client errors (a 4xx other than 408, 429, 401 and 407) and uncharged
failures out of its latency profiles. The gateway refused an uncharged attempt
before sending it, so RouteWise re-solves over the other candidates.

Optionally, implement `refresh_route_table()` (`RouteTableRefreshable`) if your
router derives state from the route table;
`ModelRouterRegistry.refresh_route_tables()` calls it at startup, once stored
weights and disabled providers are loaded. An admin route change does not call
it: the gateway publishes the model's routes as a new table, and a router built
over the old one is replaced. Implement `async start()` / `async stop()`
(`ManagedRouter`, `routers.py`) if it owns background tasks, and bootstrap
drives them.

### 2. Get the routes

After building your router, the registry calls
`attach_route_table(route_table)`; without that method it sees no routes. The
table satisfies `RouteTableView` (`apps/backend/routing/route_table.py`):

```python
def iter_effective_routes(self) -> tuple[EffectiveRoute, ...]: ...
def canonical_id(self, model_id: str) -> str: ...
```

Each `EffectiveRoute` is a frozen `(route_key, canonical_model_id, adapters)`
triple of `(adapter, weight)` pairs, with weight overrides and provider
disables applied. Snapshot it, and don't hold a lock across a dispatch.

### 3. Write the strategy module

Each strategy is a module in `apps/backend/routing/strategies/` exporting a
router class and a Pydantic params model. The complete round-robin strategy,
`apps/backend/routing/strategies/round_robin.py`:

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
        """Bind the bundle's read-only route table after construction."""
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

Copy these choices:

- `extra="forbid"` makes a typo in `router_params:` an error (Admin refuses the
  catalog, and startup skips the model) instead of a silent default.
- Accept `health_registry=` (or `**kwargs`): the registry requires it when it
  passes `RouterBuildDependencies`, and raises `TypeError` otherwise. Sharing
  it makes one endpoint's circuit visible to every router.
- Name the first parameter `params`; `build_router` calls
  `router_cls(params=validated, ...)`.
- Use `endpoint_id_for_adapter`, the id that keys health, latency profiling
  and log attribution.
- Execute through a leaf built with `binding_for_adapter()` and
  `LeafBackend.for_binding()`, called with the adapter's arguments, and keep
  admission, health and `_routing` metadata in your router. To delegate to a
  pool, send `ExecuteEndpoint` only for an exact target you resolved, else
  `DelegatePool`, with the binding and target/fallback controls in
  `RoutingRequestOptions`.

### 4. Register it at import time

Importing the module registers it. Import it at the *bottom* of
`apps/backend/routing/strategies/__init__.py`, beside the existing imports:
strategy modules import `routing.routers` at their top, so a top import would
create a cycle.

```python
from routing.strategies import fixed  # noqa: F401
from routing.strategies import round_robin  # noqa: F401
```

For an optional package, guard the import and call
`register_missing_strategy(name, reason)` under `except ImportError:`, as
`routewise` does. Selecting the strategy without the package then fails
configuration validation with your message, not the backend's import.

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

Or for the whole deployment, in the `ROUTING_POLICY` document:

```json
{
  "default_router": "round_robin"
}
```

`RoutingManager.apply()` rewrites weights only when the effective
`default_router` is `fixed`. Otherwise each model's `route:` weights stay as
written.

### 6. Test it

Add your class to `tests/unit/routing/test_router_contract.py`, the contract
every serving router must satisfy. `test_strategies.py` covers registration,
params validation and the dependency check.

```bash
uv run pytest tests/unit/routing -q
```
