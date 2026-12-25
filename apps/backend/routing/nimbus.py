"""Local admission via Nimbus leases, with one cloud attempt on decline.

The adapter asks Nimbus for a lease over a Unix socket. Nimbus owns the
engine queue, counts the prompt, tracks cache state and evaluates the cloud
TTFT against its deadline. The gateway supplies the time already spent and
the cloud TTFT estimate and coefficients (serving.adapters.engine_admission).

On admission the gateway streams directly from SGLang. On EngineDeclined
the engine has received nothing, and the request goes to the cloud once.
A failure before output uses the ordinary fallback path. Without a cloud
route, the gateway supplies an infinite cloud TTFT to disable the cutoff.

Some requests never go to the process (:func:`unsupported_locally`): what its
route cannot serve as asked goes to the cloud at once.

This gateway keeps no queue for these engines: the process holds the engine's
line. Both pools use the shared ``FixedRouter`` by default. Supplying
``router_params.routewise`` gives the cloud pool its own RouteWise router for
selection and resource accounting. Each step runs through
:mod:`routing.pool_attempts`. The design is
``docs/agents/specs/2026-11-26-nimbus-admission-design.zh.md``.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from contextlib import aclosing
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, NoReturn, cast

from routing.backends import CloudBackend, FixedCloudBackend, LocalBackend, RouteWiseCloudBackend
from routing.dependencies import RouterBuildDependencies
from routing.endpoints import endpoint_id_for_adapter
from routing.hybrid_attempt_history import merge_attempt_history, tag_backend
from routing.observability import TaskTracker, noop_task_tracker
from routing.offload import OFFLOAD_LAST_RESORT
from routing.pool_attempts import (
    AttemptLedger,
    PoolAttempt,
    StreamOutcome,
    chat_attempt,
    stream_attempt,
)
from routing.prefill_load import estimate_prefill_tokens
from routing.protocols import RoutingRequestOptions
from routing.route_scope import CanonicalEndpointIds
from routing.routers import (
    AllCircuitsOpenError,
    UnsupportedInputModalityError,
    _configured_context_window,
    _serves_caller,
    adapter_supports_modalities,
)
from serving.adapters import attempt_context
from serving.adapters.engine_admission import AdmissionTerms
from serving.adapters.upstream_limiter import (
    EngineDeclined,
    engine_address,
    is_local_endpoint,
)
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection

    from routing.routers import FixedRouter, RoutingObservation
    from routing.routewise.quota import QuotaFetcherResolver
    from routing.routewise.router import RouteWiseRouter
    from routing.strategies.nimbus import CloudTtft, NimbusParams

logger = get_logger(__name__)

__all__ = [
    "OFFLOAD_UNSUPPORTED_LOCAL",
    "AdmissionSurfacePlan",
    "NimbusRouter",
    "NimbusRoutingError",
    "cloud_ttft_ms",
    "unsupported_locally",
]

#: ``_routing["offload"]`` for a request that was never sent to the admission
#: process because its route cannot serve it as asked. A request the process
#: declined carries the process's own reason, such as ``declined_at_cutoff``, and
#: one no local route could take at all the shared ``last_resort``.
OFFLOAD_UNSUPPORTED_LOCAL = "unsupported_local"

#: The value a route declares (``ModelConfig.admission``).
_ADMISSION = "nimbus"

_LOCAL = "local"
_CLOUD = "cloud"


class NimbusRoutingError(RuntimeError):
    """The Nimbus router cannot route for the model it was given.

    A composition or configuration problem -- no route table yet, or routes that
    break what the admission process relies on -- never an upstream failure.
    """


def cloud_ttft_ms(cloud_ttft: CloudTtft, prompt_tokens: int) -> float:
    """Return the cloud's first-token time for a prompt, in milliseconds.

    A line over the prompt's length: a fixed part plus a time per prompt token,
    the prompt counted whole whatever is cached.
    """
    return cloud_ttft.fixed_ms + cloud_ttft.per_input_token_ms * prompt_tokens


def unsupported_locally(params: Mapping[str, Any]) -> str | None:
    """Identify unsupported local requests before attempting admission.

    Forced or single tool calls, legacy functions and unsupported formats
    go straight to the cloud. JSON also requires a capable local route.
    """
    form = params.get("response_format")
    if (
        form is not None
        and not (isinstance(form, Mapping) and form.get("type") == "text")
        and not _asks_for_json(params)
    ):
        return "response_format"
    if params.get("tool_choice") not in (None, "auto", "none"):
        return "tool_choice"
    if params.get("parallel_tool_calls") is False and _asks_for_tools(params):
        return "parallel_tool_calls"
    if "functions" in params or "function_call" in params:
        return "functions"
    return None


def _declined(exc: BaseException) -> bool:
    """Whether an attempt ended in the admission process's decline, sending the engine nothing."""
    return isinstance(exc, EngineDeclined)


def _asks_for_tools(params: Mapping[str, Any]) -> bool:
    return bool(params.get("tools")) and params.get("tool_choice") != "none"


def _asks_for_json(params: Mapping[str, Any]) -> bool:
    """Check the requested JSON format before matching admission_json_formats."""
    form = params.get("response_format")
    if not isinstance(form, Mapping):
        return False
    if form.get("type") == "json_object":
        return True
    spec = form.get("json_schema")
    return (
        form.get("type") == "json_schema"
        and isinstance(spec, Mapping)
        and isinstance(spec.get("name"), str)
        and isinstance(spec.get("schema"), Mapping)
    )


def _provider_type(adapter: Any) -> str:
    """Use the same precedence as Admin for routes carrying legacy metadata."""
    config = adapter.config
    metadata = getattr(config, "route_metadata", None) or {}
    return (
        str(getattr(config, "provider_type", None) or metadata.get("provider_type") or "on_demand")
        .strip()
        .lower()
    )


def _fits_window(adapter: Any, prompt_tokens: int) -> bool:
    """Whether a prompt of the estimated length fits the route's configured window.

    A route with no configured window is taken to fit, as the shared router
    takes it: it learns otherwise only from the upstream's refusal.
    """
    window = _configured_context_window(adapter)
    return window is None or prompt_tokens <= window


def _caller_owns_dispatch(options: RoutingRequestOptions | None) -> bool:
    """Whether the caller already chose the endpoint, so there is no split to make.

    A pin, a binding, a required target or a plan that owns the candidate order
    leaves nothing for this router to decide; the shared router runs it as is.
    """
    if options is None:
        return False
    return bool(
        options.pin_provider
        or options.bound_endpoint is not None
        or options.require_target
        or not options.allow_fallback
    )


def _in_range(
    pool: LocalBackend | CloudBackend,
    imposed: frozenset[str] | None,
    model_id: str,
) -> frozenset[str]:
    """Return a pool's endpoints for ``model_id`` inside the caller's range.

    The pool's own range is the one it enforces (``dispatch_scope``, derived
    again whenever the route table is refreshed), read as the pool reads it.
    Both sides are expanded to canonical endpoints first, as the hybrid layer
    does, because the caller's range may name provider labels. An empty grant
    stays empty.
    """
    declared = pool.dispatch_scope(model_id)
    if not declared:
        return frozenset()
    own = pool.scope_endpoints(declared, model_id)
    if imposed is None:
        return own
    return own & pool.scope_endpoints(imposed, model_id)


def _eligible_cloud_endpoints(
    fixed: FixedRouter,
    model_id: str,
    cloud: frozenset[str],
    required_modalities: frozenset[str],
    routewise: RouteWiseRouter | None,
    prompt_tokens: int,
) -> frozenset[str]:
    """Return the eligible endpoints when the cloud pool can serve this request.

    Asked of the shared router's own candidate query (``eligible_adapters``:
    weight and circuit) over a range already fitted to the prompt, narrowed by
    the request's media and the caller's keys. A request no cloud route can take
    is sent to the process with no cloud time: declining it would only fail it.
    """
    try:
        candidates = fixed.eligible_adapters(model_id, endpoint_scope=cloud)
    except Exception:  # the route can vanish between the plan and the read
        return frozenset()
    eligible = CanonicalEndpointIds(
        endpoint_id_for_adapter(adapter)
        for adapter, _weight in candidates
        if adapter_supports_modalities(adapter, required_modalities)
    )
    if not eligible or routewise is None:
        return eligible
    return routewise.feasible_endpoints(model_id, eligible, prompt_tokens=prompt_tokens)


def _frame(routing: dict[str, Any]) -> dict[str, Any]:
    """Build a synthetic routing chunk, as the shared router's ``routing_chunk`` does."""
    return {"choices": [], "_routing": routing}


@dataclass(frozen=True, slots=True)
class _Step:
    """What one step's routing metadata says about the step before it.

    The serving layer reads a routing frame flagged ``fallback`` as the start of
    a new upstream and lets its keys replace the ones before it, and a pool that
    moves on to another of its routes sends such a frame of its own. So a step
    restates its history in the frame it opens with, on every frame its pool
    sends, and on the response or the error it ends with.

    Attributes:
        decision: The pool chosen for this step, recorded on its frames and
            reply. A refusal that dispatches no pool has no decision.
        after_local: Whether the local step ran before this one, which makes this
            step a new attempt.
        earlier: The failed attempts of the step before this one.
        offload: Why the request left its engine (``_routing["offload"]``), or
            None when it did not.
    """

    decision: dict[str, str] | None = None
    after_local: bool = False
    earlier: tuple[dict[str, Any], ...] = ()
    offload: str | None = None

    def mark(self, routing: dict[str, Any]) -> None:
        """Mark a routing block as offloaded, as the shared router marks its own.

        ``setdefault``, so a block built further upstream keeps what it says.
        """
        if self.offload is not None:
            routing.setdefault("offload", self.offload)

    def lead_frame(self) -> dict[str, Any] | None:
        """Return the routing chunk this step opens with, or None when it has nothing to say."""
        routing: dict[str, Any] = {}
        if self.after_local:
            routing["fallback"] = True
        if self.earlier:
            routing["failed_attempts"] = list(self.earlier)
        self.mark(routing)
        return _frame(routing) if routing else None

    def stamp(self, routing: dict[str, Any]) -> None:
        """Restate this step's history on a routing frame its pool sent."""
        routing["nimbus"] = self.decision
        self.mark(routing)
        if self.earlier and routing.get("fallback"):
            existing = routing.get("failed_attempts")
            routing["failed_attempts"] = [
                *self.earlier,
                *(existing if isinstance(existing, list) else []),
            ]

    def served(self, response: dict[str, Any], backend: str) -> dict[str, Any]:
        """Record on a response which step answered it, and why it left its engine."""
        merge_attempt_history(response, list(self.earlier))
        routing = response.get("_routing")
        if not isinstance(routing, dict):
            routing = {}
            response["_routing"] = routing
        if self.after_local:
            routing["fallback"] = True
        routing["nimbus"] = self.decision
        self.mark(routing)
        tag_backend(response, backend)
        return response


@dataclass(frozen=True, slots=True)
class _Plan:
    """One request's terms, decided when it arrives.

    ``local`` is the first step's options, or None when the request is not sent
    to an admission process: no declared route can take it, or its route cannot
    serve it as asked (``unsupported`` then says what). ``terms`` is what the
    process is told. The cloud step works its range out again just before it
    runs, so a route table edited meanwhile is read as it stands. ``capped`` and
    ``too_long`` say why the ranges were narrower than the pools', for the error
    a request no side can take is told.
    """

    base: RoutingRequestOptions
    imposed: frozenset[str] | None
    prompt_tokens: int
    local: RoutingRequestOptions | None
    terms: AdmissionTerms
    unsupported: str | None = None
    capped: bool = False
    too_long: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class AdmissionSurfacePlan:
    """Where a request goes, for a surface that dispatches its own adapter.

    ``/v1/messages`` forwards an Anthropic body the router has no method for,
    so it picks the adapter itself; this is what
    :meth:`NimbusRouter.surface_plan` tells it, by the router's own rules.

    Attributes:
        local: The declared endpoints the request may be sent to first, empty
            when it is not sent to an admission process at all.
        cloud: The endpoints it may go to instead.
        terms: What the process is told about the request.
        unsupported: What in the request the process's route cannot serve as
            asked, or None.
        capped: Whether the cloud's input limit left the request no cloud route.
        too_long: The routes left out because their configured context window
            cannot fit the prompt.
    """

    local: frozenset[str]
    cloud: frozenset[str]
    terms: AdmissionTerms
    unsupported: str | None = None
    capped: bool = False
    too_long: frozenset[str] = frozenset()

    @property
    def offload(self) -> str:
        """Return ``_routing["offload"]`` for a request that is not sent to the process."""
        return OFFLOAD_UNSUPPORTED_LOCAL if self.unsupported is not None else OFFLOAD_LAST_RESORT


class NimbusRouter:
    """Send a model's requests to the admission process beside its engine, then the cloud.

    Built by the strategy registry (``build_router``) with its parameters, then
    handed the shared ``FixedRouter`` by ``ModelRouterRegistry`` through
    :meth:`attach_route_table`, scoped to its one model. This router manages
    its cloud backend's lifecycle.

    Args:
        params: The model's validated ``router_params``.
        health_registry: Process-wide endpoint health shared with the cloud router.
    """

    def __init__(
        self,
        *,
        params: NimbusParams,
        health_registry: Any = None,
        dispatch_gate: Any = None,
        quota_fetcher_resolver: QuotaFetcherResolver | None = None,
        task_tracker: TaskTracker = noop_task_tracker,
        runtime_state: Any = None,
        stage_runtime_state: bool = False,
        worker_count: int | None = None,
    ) -> None:
        self._health_registry = health_registry
        self._dispatch_gate = dispatch_gate
        self._quota_fetcher_resolver = quota_fetcher_resolver
        self._task_tracker = task_tracker
        self._runtime_state = runtime_state
        self._stage_runtime_state = bool(stage_runtime_state)
        self._worker_count = worker_count
        self._params = params
        self._fixed: FixedRouter | None = None
        self._model_id: str | None = None
        self._local: LocalBackend | None = None
        self._cloud: CloudBackend | None = None
        self._started = False
        self._lifecycle_lock = asyncio.Lock()

    @property
    def dispatch_gate(self) -> Any:
        """Return the outbound security dispatch gate, if attached."""
        return self._dispatch_gate

    @dispatch_gate.setter
    def dispatch_gate(self, value: Any) -> None:
        self._dispatch_gate = value
        rw = self.cloud_routewise_router
        if rw is not None:
            rw.dispatch_gate = value

    def activate_runtime_state(self) -> Any | None:
        """Activate any staged cloud RouteWiseRuntimeState upon atomic bundle publish."""
        self._stage_runtime_state = False
        rw = self.cloud_routewise_router
        if rw is not None:
            return rw.activate_runtime_state()
        return None

    # ------------------------------------------------------------------
    # Composition
    # ------------------------------------------------------------------

    @property
    def params(self) -> NimbusParams:
        """Return this router's parameters."""
        return self._params

    @property
    def model_id(self) -> str | None:
        """Return the one model this router serves, once attached."""
        return self._model_id

    def decision_metadata(self, model_id: str, *, local: bool) -> dict[str, str]:
        """Name the serving pool and, for a logged alias, its owner at dispatch.

        Both chat and Messages keep registry aliases in the log's model_id.
        The attached router owns the canonical id even if the alias later moves.
        """
        decision = {"destination": "local" if local else "remote"}
        if self._model_id is not None and self._model_id != model_id:
            decision["model_id"] = self._model_id
        return decision

    @property
    def uses_cloud_routewise(self) -> bool:
        """Return whether the model enables RouteWise for cloud requests."""
        return self._params.routewise is not None

    @property
    def cloud_backend(self) -> CloudBackend | None:
        """Return the scoped pool for surfaces that handle local admission themselves."""
        return self._cloud

    @property
    def cloud_routewise_router(self) -> RouteWiseRouter | None:
        """Return the attached RouteWise router for settings and probes, if any."""
        return self._cloud.router if isinstance(self._cloud, RouteWiseCloudBackend) else None

    def attach_route_table(
        self,
        route_table: Any,
        *,
        model_scope: Collection[str] | None = None,
    ) -> None:
        """Bind the shared ``FixedRouter`` and the one model this router serves.

        Builds the two pools over it: the model's routes that declare the
        admission process and the rest, each read from the live route table on
        every request.

        Raises:
            NimbusRoutingError: ``model_scope`` does not name exactly one model,
                or the model's routes break what the process relies on
                (:meth:`route_problems`).
        """
        scope = frozenset(model_scope or ())
        if len(scope) != 1:
            raise NimbusRoutingError(
                f"router: nimbus serves exactly one model and was given {sorted(scope)}"
            )
        (model_id,) = scope
        self._fixed = route_table
        self._model_id = model_id
        problems = self.route_problems()
        if problems:
            raise NimbusRoutingError(
                f"router: nimbus cannot serve model {model_id!r}: {problems[0]}"
            )
        self._local = LocalBackend(
            route_table, endpoint_scope=self._local_scope, model_scope={model_id}
        )
        if self._params.routewise is None:
            self._cloud = FixedCloudBackend(
                route_table, endpoint_scope=self._cloud_scope, model_scope={model_id}
            )
            return

        from routing.strategies import build_router, validate_router_config

        dependencies = (
            RouterBuildDependencies(
                health_registry=self._health_registry,
                dispatch_gate=self._dispatch_gate,
                quota_fetcher_resolver=self._quota_fetcher_resolver,
                task_tracker=self._task_tracker,
                worker_count=self._worker_count,
            )
            if self._health_registry is not None
            else None
        )
        if self._runtime_state is not None or self._stage_runtime_state:
            from routing.routewise.router import RouteWiseRouter as _RWR

            validated_rw = validate_router_config(
                "routewise",
                self._params.routewise,
                dependencies=dependencies,
            )
            router = _RWR(
                params=validated_rw,
                health_registry=self._health_registry,
                dispatch_gate=self._dispatch_gate,
                quota_fetcher_resolver=self._quota_fetcher_resolver,
                task_tracker=self._task_tracker,
                runtime_state=self._runtime_state,
                stage_runtime_state=self._stage_runtime_state,
                worker_count=self._worker_count,
            )
        else:
            router = cast(
                "RouteWiseRouter",
                build_router("routewise", self._params.routewise, dependencies=dependencies),
            )
            if self._dispatch_gate is not None and getattr(router, "dispatch_gate", None) is None:
                router.dispatch_gate = self._dispatch_gate
            if (
                self._quota_fetcher_resolver is not None
                and getattr(router, "_quota_fetcher_resolver", None) is None
            ):
                router._quota_fetcher_resolver = self._quota_fetcher_resolver
                if getattr(router.quota_snapshots, "_resolver", None) is None:
                    router.quota_snapshots._resolver = self._quota_fetcher_resolver
            if (
                self._task_tracker is not noop_task_tracker
                and getattr(router, "_task_tracker", noop_task_tracker) is noop_task_tracker
            ):
                router._task_tracker = self._task_tracker
            if self._worker_count is not None and getattr(router, "_worker_count", None) is None:
                router._worker_count = self._worker_count
        router.set_allow_uncalibrated_quota_only(True)
        self._cloud = RouteWiseCloudBackend(
            router,
            table=route_table,
            endpoint_scope=self._cloud_scope,
            model_scope={model_id},
            manage_lifecycle=True,
        )

    def _adapters(self) -> list[Any]:
        """Return every adapter on the model's route now, weight 0 included."""
        route = self._fixed.routes.get(self._model_id) if self._fixed is not None else None
        if route is None or not route.adapters:
            return []
        return [adapter for adapter, _weight in route.adapters]

    @staticmethod
    def _declares(adapter: Any) -> bool:
        return getattr(adapter.config, "admission", None) == _ADMISSION

    @staticmethod
    def _self_hosted(adapter: Any) -> bool:
        return is_local_endpoint(
            getattr(adapter.config, "base_url", None),
            deployment_type=getattr(adapter.config, "deployment_type", "auto"),
        )

    def _declared_adapters(self) -> list[Any]:
        """Return the model's routes that declare the admission process."""
        return [adapter for adapter in self._adapters() if self._declares(adapter)]

    def route_problems(self) -> list[str]:
        """Return why the model's routes cannot be served by this router, empty when they can.

        Every sender must acquire a lease from the same Nimbus process.
        The gateway checks what it can see in the local route table:

        - at least one route declares the process, and at least one does not;
        - a route that declares it is self-hosted by the gateway's one
          classification, so no outbound limit queues its requests here first;
        - no route of the model reaches the same address without declaring it;
        - every other route is a cloud route: a self-hosted engine with no
          process in front has no queue at all under this router;
        - admission routes declare text input only, which is all the process serves;
        - only a RouteWise cloud pool can account for quota or concurrency.

        Operators must pair each socket with its SGLang URL and ensure that
        all gateways using the engine share the same admission process.
        """
        model_id = self._model_id
        declared = self._declared_adapters()
        others = [adapter for adapter in self._adapters() if not self._declares(adapter)]
        problems: list[str] = []
        route = self._fixed.routes.get(model_id) if self._fixed is not None else None
        if not declared and not getattr(route, "nimbus_local_pending", False):
            problems.append(f'no route of model {model_id!r} declares admission: "nimbus"')
        if not others:
            problems.append(f"model {model_id!r} needs a cloud route beside its declared ones")
        addresses = set()
        for adapter in declared:
            endpoint = endpoint_id_for_adapter(adapter)
            base_url = getattr(adapter.config, "base_url", None)
            addresses.add(engine_address(base_url))
            if not self._self_hosted(adapter):
                problems.append(
                    f"route {endpoint} declares admission but is not self-hosted: "
                    "set deployment_type: self_hosted"
                )
            modalities = set(getattr(adapter.config, "input_modalities", None) or ["text"])
            if modalities - {"text"}:
                problems.append(
                    f"route {endpoint} declares admission and input other than text "
                    f"({sorted(modalities - {'text'})}), which the process does not serve"
                )
            provider_type = _provider_type(adapter)
            if provider_type in ("quota", "concurrency"):
                problems.append(
                    f"route {endpoint} declares admission and provider_type {provider_type!r}: "
                    "Nimbus admission routes cannot use quota or concurrency"
                )
        for adapter in others:
            endpoint = endpoint_id_for_adapter(adapter)
            provider_type = _provider_type(adapter)
            if not self.uses_cloud_routewise and provider_type in ("quota", "concurrency"):
                problems.append(
                    f"route {endpoint} declares provider_type {provider_type!r}, "
                    "which requires router_params.routewise on router: nimbus"
                )
            if engine_address(getattr(adapter.config, "base_url", None)) in addresses:
                problems.append(
                    f"route {endpoint} reaches a declared route's address without declaring "
                    "admission itself"
                )
            elif self._self_hosted(adapter):
                problems.append(
                    f"route {endpoint} is self-hosted and declares no admission: under "
                    "router: nimbus every self-hosted route goes through the process"
                )
        return problems

    def _local_scope(self) -> frozenset[str]:
        """Return the model's declared endpoints, read from the live table."""
        return CanonicalEndpointIds(
            endpoint_id_for_adapter(adapter) for adapter in self._declared_adapters()
        )

    def _cloud_scope(self) -> frozenset[str]:
        """Return the model's cloud endpoints, read from the live table.

        Neither a declared route nor any other self-hosted one: a route edited
        into a bare engine since this router was attached gets none of its
        requests, since nothing would queue for it. A live edit must also
        never send a resource route through Fixed without accounting.
        """
        return CanonicalEndpointIds(
            endpoint_id_for_adapter(adapter)
            for adapter in self._adapters()
            if not self._declares(adapter)
            and not self._self_hosted(adapter)
            and (
                self.uses_cloud_routewise or _provider_type(adapter) not in ("quota", "concurrency")
            )
        )

    def _require_attached(self) -> tuple[FixedRouter, LocalBackend, CloudBackend]:
        if self._fixed is None or self._local is None or self._cloud is None:
            raise NimbusRoutingError("router: nimbus was used before its route table was attached")
        return self._fixed, self._local, self._cloud

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> bool:
        """Start this router and its cloud backend once."""
        async with self._lifecycle_lock:
            if self._started:
                return False
            if self._cloud is not None:
                await self._cloud.start()
            self._started = True
            return True

    async def pause_maintenance(self) -> None:
        """Pause cloud background maintenance loops without stopping this router."""
        async with self._lifecycle_lock:
            cloud_rw = self.cloud_routewise_router
            if cloud_rw is not None:
                pause_fn = getattr(cloud_rw, "pause_maintenance", None)
                if callable(pause_fn):
                    await pause_fn()

    async def stop(self) -> bool:
        """Stop this router and its owned cloud work once."""
        async with self._lifecycle_lock:
            if not self._started:
                return False
            if self._cloud is not None:
                await self._cloud.stop()
            self._started = False
            return True

    def refresh_route_table(self) -> None:
        """Follow a route edit: the pools re-derive their range.

        Never raises, as the registry refreshes every router in one pass. Routes
        an edit left breaking what the process relies on are logged; the ranges
        (:meth:`_local_scope`, :meth:`_cloud_scope`) already leave out the ones
        that would bypass the process.
        """
        for pool in (self._local, self._cloud):
            refresh = getattr(pool, "refresh_route_table", None)
            if callable(refresh):
                refresh()
        if self._fixed is None:
            return
        problems = self.route_problems()
        if problems:
            logger.error(
                "nimbus_routes_invalid",
                extra={
                    "event": "nimbus_routes_invalid",
                    "model": self._model_id,
                    "problems": problems,
                },
            )

    # ------------------------------------------------------------------
    # Planning
    # ------------------------------------------------------------------

    def _plan(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        routing_options: RoutingRequestOptions | None,
        params: dict[str, Any],
    ) -> _Plan:
        """Decide one request's steps and what the admission process is told."""
        prompt_tokens = estimate_prefill_tokens(
            messages,
            tools=params.get("tools"),
            response_format=params.get("response_format"),
        )
        imposed = routing_options.endpoint_scope if routing_options is not None else None
        base = routing_options if routing_options is not None else RoutingRequestOptions()
        sides = self.surface_plan(
            model_id,
            prompt_tokens,
            asks=params,
            imposed=imposed,
            required_modalities=base.required_modalities,
            session_id=params.get("session_id"),
            request_id=params.get("request_id"),
            caller_role=base.caller_role,
        )
        return _Plan(
            base=base,
            imposed=imposed,
            prompt_tokens=prompt_tokens,
            # One process is asked, once: it answers for its engine, and a second
            # would be asked later with less of the budget left.
            local=(
                replace(base, endpoint_scope=sides.local, allow_fallback=False)
                if sides.local
                else None
            ),
            terms=sides.terms,
            unsupported=sides.unsupported,
            capped=sides.capped,
            too_long=sides.too_long,
        )

    def surface_plan(
        self,
        model_id: str,
        prompt_tokens: int,
        *,
        asks: Mapping[str, Any] | None = None,
        imposed: frozenset[str] | None = None,
        required_modalities: frozenset[str] = frozenset(),
        session_id: str | None = None,
        request_id: str | None = None,
        caller_role: str | None = None,
    ) -> AdmissionSurfacePlan:
        """Plan a request for a surface that dispatches its own adapter.

        The ranges, the check of what the process's route cannot serve and the
        terms of this router's own requests, so a surface that cannot hand this
        router its request still follows the same rule. ``asks`` is what the
        request asks in the chat parameters' terms (``tools``, ``tool_choice``,
        ``parallel_tool_calls``, ``response_format``), ``imposed`` the caller's
        range, and ``required_modalities`` the media it carries, which a cloud
        route must accept for the process to be told a cloud time at all.
        """
        _fixed, local_pool, _cloud_pool = self._require_attached()
        asks = asks or {}
        unsupported = unsupported_locally(asks)
        local: frozenset[str] = frozenset()
        too_long_local: frozenset[str] = frozenset()
        if unsupported is None:
            in_range = _in_range(local_pool, imposed, model_id)
            if in_range and _asks_for_tools(asks):
                reads_tools = self._declaring(in_range, "supports_tools")
                if not reads_tools:
                    unsupported = "tools"
                in_range = reads_tools
            if in_range and _asks_for_json(asks):
                # The process passes the format on, and the adapter sends it one.
                formats = self._declaring(
                    in_range, "admission_json_formats", "supports_structured_output"
                )
                if not formats:
                    unsupported = "response_format"
                in_range = formats
            local, too_long_local = self._fitting(model_id, in_range, prompt_tokens)
        cloud, too_long_cloud, capped = self._cloud_range(
            model_id,
            imposed,
            prompt_tokens,
            required_modalities,
            caller_role=caller_role,
        )
        line = self._params.cloud_ttft
        return AdmissionSurfacePlan(
            local=local,
            cloud=cloud,
            terms=AdmissionTerms(
                remote_ttft_ms=cloud_ttft_ms(line, prompt_tokens) if cloud else math.inf,
                session_id=session_id,
                request_id=request_id,
                prompt_tokens=prompt_tokens,
                # The line itself, for the process to count at its exact tokens;
                # none when no cloud route takes the request.
                remote_ttft_fixed_ms=line.fixed_ms if cloud else None,
                remote_ttft_per_token_ms=line.per_input_token_ms if cloud else None,
            ),
            unsupported=unsupported,
            capped=capped,
            too_long=too_long_local | too_long_cloud,
        )

    def _declaring(self, endpoints: frozenset[str], *capabilities: str) -> frozenset[str]:
        """Return the endpoints among ``endpoints`` whose route declares all ``capabilities``.

        ``supports_tools`` for a request with tools, and ``admission_json_formats``
        with ``supports_structured_output`` for one with a JSON reply format.
        """
        return frozenset(
            endpoint_id_for_adapter(adapter)
            for adapter in self._declared_adapters()
            if endpoint_id_for_adapter(adapter) in endpoints
            and all(getattr(adapter.config, capability, False) for capability in capabilities)
        )

    def _fitting(
        self, model_id: str, endpoints: frozenset[str], prompt_tokens: int
    ) -> tuple[frozenset[str], frozenset[str]]:
        """Split endpoints into those whose configured window fits the prompt, and the rest."""
        adapters = {endpoint_id_for_adapter(adapter): adapter for adapter in self._adapters()}
        too_long = frozenset(
            endpoint
            for endpoint in endpoints
            if endpoint in adapters and not _fits_window(adapters[endpoint], prompt_tokens)
        )
        return CanonicalEndpointIds(endpoints - too_long), too_long

    def _cloud_range(
        self,
        model_id: str,
        imposed: frozenset[str] | None,
        prompt_tokens: int,
        required_modalities: frozenset[str],
        *,
        caller_role: str | None = None,
    ) -> tuple[frozenset[str], frozenset[str], bool]:
        """Return the cloud endpoints a step may use now, those too small, and whether the cap cut it."""
        fixed, _local_pool, cloud_pool = self._require_attached()
        cloud = _in_range(cloud_pool, imposed, model_id) & self._cloud_scope()
        # Limit the cloud solve to endpoints whose keys can serve this caller.
        cloud = frozenset(
            endpoint
            for adapter in self._adapters()
            if (endpoint := endpoint_id_for_adapter(adapter)) in cloud
            and _serves_caller(adapter, caller_role=caller_role)
        )
        cloud, too_long = self._fitting(model_id, cloud, prompt_tokens)
        cap = self._params.cloud_max_input_tokens
        capped = bool(cloud) and cap is not None and prompt_tokens > cap
        if not cloud or capped:
            return frozenset(), too_long, capped
        eligible = _eligible_cloud_endpoints(
            fixed, model_id, cloud, required_modalities, self.cloud_routewise_router, prompt_tokens
        )
        return eligible, too_long, False

    def _cloud_options(self, model_id: str, plan: _Plan) -> RoutingRequestOptions | None:
        """Return the cloud step's options with its range worked out now, or None for none."""
        cloud, _too_long, _capped = self._cloud_range(
            model_id,
            plan.imposed,
            plan.prompt_tokens,
            plan.base.required_modalities,
            caller_role=plan.base.caller_role,
        )
        # The shared router's affinity belongs to the caller's local engine.
        return replace(plan.base, endpoint_scope=cloud, affinity=False) if cloud else None

    @staticmethod
    def _decline(ledger: AttemptLedger) -> EngineDeclined | None:
        """Return the process's decline of this request, when the local step ended in one."""
        return next((exc for exc in ledger.unsent if isinstance(exc, EngineDeclined)), None)

    def _cloud_step(self, model_id: str, ledger: AttemptLedger, plan: _Plan) -> _Step:
        """Return the cloud step of a request the local step did not serve.

        Its reason is the process's own when it declined the request,
        ``unsupported_local`` when the request was never sent to it for what it
        asks, ``last_resort`` when no declared route could take it at all, and
        none after a local failure alone, which goes to the cloud as an ordinary
        fallback.
        """
        declined = self._decline(ledger)
        if plan.local is None:
            reason: str | None = (
                OFFLOAD_UNSUPPORTED_LOCAL if plan.unsupported is not None else OFFLOAD_LAST_RESORT
            )
        elif declined is not None:
            reason = declined.decision
        elif ledger.refusals and not ledger.errors:
            reason = OFFLOAD_LAST_RESORT
        else:
            reason = None
        return _Step(
            decision=self.decision_metadata(model_id, local=False),
            after_local=plan.local is not None,
            earlier=tuple(ledger.attempts),
            offload=reason,
        )

    def _log_offload(self, model_id: str, plan: _Plan, step: _Step, ledger: AttemptLedger) -> None:
        if step.offload is None:
            return
        extra: dict[str, Any] = {
            "event": "route_offload",
            "model_id": model_id,
            "reason": step.offload,
            "router": "nimbus",
            # Named here, not left to the formatter: the plain one adds no
            # request context, and the line is read beside the process's record.
            "request_id": plan.terms.request_id,
            "estimated_prompt_tokens": plan.prompt_tokens,
        }
        declined = self._decline(ledger)
        if declined is not None:
            extra["ttft_left_ms"] = declined.ttft_left_ms
            extra["engine_request_id"] = declined.engine_request_id
        elif plan.unsupported is not None:
            extra["unsupported"] = plan.unsupported
        logger.info("route_offload", extra=extra)

    def _finish(
        self,
        ledger: AttemptLedger,
        model_id: str,
        routing_options: RoutingRequestOptions | None,
        plan: _Plan,
        step: _Step,
    ) -> NoReturn:
        """Raise the error a request no step served is told.

        A failure is the caller's answer, as the ledger picks it. A request that
        only ever met a decline -- the process would not take it and no cloud
        route could -- is told that no route can take it, the shared router's own
        error for it, which the serving layer answers 503: the decline itself
        carries no status, and is not the caller's to read. One whose media no
        enabled route of the model accepts is told that instead of what the
        pools refused it with (:meth:`_media_no_route_takes`).
        """
        declined = self._decline(ledger)
        if declined is not None and not ledger.errors and not ledger.refusals:
            raise self._nothing_takes(model_id, routing_options, plan, declined) from declined
        if not ledger.errors:
            unsupported = self._media_no_route_takes(model_id, plan, ledger)
            if unsupported is not None:
                raise unsupported
        ledger.raise_after(
            lambda: self._nothing_takes(model_id, routing_options, plan, None), mark=step.mark
        )

    def _media_no_route_takes(
        self, model_id: str, plan: _Plan, ledger: AttemptLedger
    ) -> UnsupportedInputModalityError | None:
        """Return the error for a request whose media no enabled route of the model accepts.

        The shared router's rule (``FixedRouter.accepts_input_modalities``), so
        this router answers it as ``router: fixed`` does: 400, never a 503 a
        client retries. Each pool only refused the media in its own range, and
        a muted cloud route is not even asked. Judged only over the whole model:
        a caller that imposed a range may find the media's route outside it, and
        is told the pools' refusal as before.
        """
        required = plan.base.required_modalities
        if not required or plan.imposed is not None:
            return None
        fixed, _local_pool, _cloud_pool = self._require_attached()
        if fixed.accepts_input_modalities(model_id, required):
            return None
        return UnsupportedInputModalityError(
            f"No enabled route for model {model_id} accepts input modalities {sorted(required)}"
            + "".join(f"; {refusal}" for refusal in ledger.refusals),
            model_id=model_id,
            modalities=required,
        )

    @staticmethod
    def _chosen_terms(params: Mapping[str, Any]) -> AdmissionTerms:
        """Return what the process is told of a request whose caller chose the endpoint.

        A pin, a binding or a required target leaves this router no cloud step,
        so no cloud route takes the request over: it is told there is no cloud
        time, and keeps the request unless the engine cannot serve it at all.
        """
        return AdmissionTerms(
            remote_ttft_ms=math.inf,
            session_id=params.get("session_id"),
            request_id=params.get("request_id"),
        )

    @staticmethod
    def _declined_where_chosen(model_id: str, declined: EngineDeclined) -> AllCircuitsOpenError:
        """Build the error for a request declined at the endpoint its caller chose.

        The shared router's error for a request no route can take, as a request
        this router declined on both sides is told (:meth:`_nothing_takes`): the
        decline carries no status, and raised as it is the serving layer would
        answer it as an internal fault.
        """
        return AllCircuitsOpenError(
            f"No route for model {model_id} can take this request: its engine declined it "
            f"({declined.decision}) at the endpoint the caller chose"
        )

    def _nothing_takes(
        self,
        model_id: str,
        routing_options: RoutingRequestOptions | None,
        plan: _Plan,
        declined: EngineDeclined | None,
    ) -> AllCircuitsOpenError:
        """Build the error for a request neither side could take."""
        detail = f"No route for model {model_id} can take this request"
        scope = routing_options.endpoint_scope if routing_options is not None else None
        if scope is not None:
            detail += f" inside the dispatch scope: {sorted(scope)}"
        if declined is not None:
            detail += f"; its engine declined it ({declined.decision}) and no cloud route takes it"
        if plan.too_long:
            detail += (
                f"; its estimated prompt of {plan.prompt_tokens} tokens is longer than "
                f"the context window of {sorted(plan.too_long)}"
            )
        if plan.capped:
            detail += (
                "; its estimated prompt is over cloud_max_input_tokens "
                f"({self._params.cloud_max_input_tokens}), so no cloud route takes it"
            )
        return AllCircuitsOpenError(detail)

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    async def chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        """Route one non-streaming request through at most two steps."""
        fixed, local_pool, cloud_pool = self._require_attached()
        if _caller_owns_dispatch(routing_options):
            try:
                with attempt_context.push_attempt_state(admission_terms=self._chosen_terms(params)):
                    return await fixed.chat_completion(
                        model_id, messages, routing_options=routing_options, **params
                    )
            except EngineDeclined as declined:
                raise self._declined_where_chosen(model_id, declined) from declined
        plan = self._plan(model_id, messages, routing_options, params)
        with AttemptLedger() as ledger:

            async def run(
                pool: Any, name: str, options: RoutingRequestOptions, *, may_decline: bool
            ) -> dict[str, Any] | None:
                return await chat_attempt(
                    PoolAttempt(
                        backend=pool, backend_name=name, endpoint_id=None, routing_options=options
                    ),
                    model_id=model_id,
                    messages=messages,
                    params=params,
                    ledger=ledger,
                    left_unsent=_declined if may_decline else None,
                )

            step = _Step(decision=self.decision_metadata(model_id, local=True))
            if plan.local is not None:
                with attempt_context.push_attempt_state(admission_terms=plan.terms):
                    response = await run(local_pool, _LOCAL, plan.local, may_decline=True)
                if response is not None:
                    return step.served(response, _LOCAL)
            ended = bool(ledger.errors) and ledger.refusals_end_plan(model_id)
            cloud = None if ended else self._cloud_options(model_id, plan)
            if cloud is not None:
                step = self._cloud_step(model_id, ledger, plan)
                self._log_offload(model_id, plan, step, ledger)
                response = await run(cloud_pool, _CLOUD, cloud, may_decline=False)
                if response is not None:
                    return step.served(response, _CLOUD)
            else:
                step = _Step(after_local=plan.local is not None, earlier=tuple(ledger.attempts))
            self._finish(ledger, model_id, routing_options, plan, step)

    def stream_chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        **params: Any,
    ) -> AsyncIterator[Any]:
        """Route one streaming request through at most two steps.

        Nothing runs until the first read, as in the shared router. The cloud
        step opens with a routing frame that marks a new attempt, so the request
        log names the route that answered and why the request left its engine.
        """
        return self._stream(model_id, messages, routing_options, params)

    async def _stream(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        routing_options: RoutingRequestOptions | None,
        params: dict[str, Any],
    ) -> AsyncIterator[Any]:
        fixed, local_pool, cloud_pool = self._require_attached()
        if _caller_owns_dispatch(routing_options):
            try:
                with attempt_context.push_attempt_state(admission_terms=self._chosen_terms(params)):
                    async with aclosing(
                        fixed.stream_chat_completion(
                            model_id, messages, routing_options=routing_options, **params
                        )
                    ) as chunks:
                        async for chunk in chunks:
                            yield chunk
            except EngineDeclined as declined:
                raise self._declined_where_chosen(model_id, declined) from declined
            return
        plan = self._plan(model_id, messages, routing_options, params)
        with AttemptLedger() as ledger:

            def run(
                pool: Any,
                name: str,
                options: RoutingRequestOptions,
                outcome: StreamOutcome,
                step: _Step,
                *,
                may_decline: bool,
            ) -> Any:
                # Closing the pool stream also releases any unfinished lease.
                return aclosing(
                    stream_attempt(
                        PoolAttempt(
                            backend=pool,
                            backend_name=name,
                            endpoint_id=None,
                            routing_options=options,
                        ),
                        model_id=model_id,
                        messages=messages,
                        params=params,
                        ledger=ledger,
                        outcome=outcome,
                        lead_frame=step.lead_frame,
                        stamp=step.stamp,
                        left_unsent=_declined if may_decline else None,
                    )
                )

            step = _Step(decision=self.decision_metadata(model_id, local=True))
            if plan.local is not None:
                outcome = StreamOutcome()
                # Pushed around the whole step, as the shared router pushes its own
                # dispatch terms around a stream: the adapter reads them as it sends.
                with attempt_context.push_attempt_state(admission_terms=plan.terms):
                    async with run(
                        local_pool, _LOCAL, plan.local, outcome, step, may_decline=True
                    ) as chunks:
                        async for chunk in chunks:
                            yield chunk
                if outcome.served:
                    return
            ended = bool(ledger.errors) and ledger.refusals_end_plan(model_id)
            cloud = None if ended else self._cloud_options(model_id, plan)
            if cloud is not None:
                step = self._cloud_step(model_id, ledger, plan)
                self._log_offload(model_id, plan, step, ledger)
                outcome = StreamOutcome()
                async with run(
                    cloud_pool, _CLOUD, cloud, outcome, step, may_decline=False
                ) as chunks:
                    async for chunk in chunks:
                        yield chunk
                if outcome.served:
                    return
            else:
                step = _Step(after_local=plan.local is not None, earlier=tuple(ledger.attempts))
            self._finish(ledger, model_id, routing_options, plan, step)

    # ------------------------------------------------------------------
    # Feedback and status
    # ------------------------------------------------------------------

    def record_observation(self, obs: RoutingObservation) -> None:
        """Keep terminal feedback with the cloud decision that served the request."""
        # A live route edit can remove the winner before its observation arrives.
        decision = obs.strategy_metadata.get("routewise")
        cloud_endpoints = (
            {
                endpoint
                for endpoint in (
                    decision.get("final_endpoint"),
                    decision.get("backup_provider"),
                )
                if isinstance(endpoint, str)
            }
            if isinstance(decision, dict)
            else set()
        )
        cloud_decision = (
            obs.terminal
            and obs.request_id is not None
            and isinstance(decision, dict)
            and decision.get("request_id") == obs.request_id
            and obs.endpoint_id in cloud_endpoints
        )
        if isinstance(self._cloud, RouteWiseCloudBackend) and (
            self._cloud.owns_observation(obs)
            or (cloud_decision and self._cloud.owns_model(obs.model_id))
        ):
            self._cloud.record_observation(obs)
        elif self._fixed is not None:
            self._fixed.record_observation(obs)

    def get_provider_status(self) -> dict[str, dict[str, Any]]:
        """Return the shared router's endpoint health and circuit state."""
        return self._fixed.get_provider_status() if self._fixed is not None else {}

    def canonical_id(self, model_id: str) -> str:
        """Resolve ``model_id`` through the shared router."""
        return self._fixed.canonical_id(model_id) if self._fixed is not None else model_id
