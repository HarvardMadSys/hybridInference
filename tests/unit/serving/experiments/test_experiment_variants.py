"""Engine variants: what a target reaches, what a request needs of it, and where a shadow goes.

The checks a save shares with each sample are exercised through the Admin API
in ``test_admin_experiments.py``; these cover what only the data plane uses.
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from routing.endpoint_health import DispatchClaim
from routing.prefill_load import PrefillLoadTracker
from routing.protocols import RoutingRequestOptions
from routing.routers import EXCLUSION_PROVIDER_DISABLED, RoutingObservation
from serving.adapters.engine_admission import admission_context
from serving.config.experiments import EngineTarget
from serving.exceptions import UpstreamStreamIdleError
from serving.experiments.context import namespaced
from serving.experiments.variants import (
    MESSAGES_STREAM_IDLE,
    EngineDispatch,
    Inventory,
    MessagesTarget,
    RequestNeeds,
    Route,
    ServingPlan,
    ShadowHealth,
    build_inventory,
    capability_gap,
    check_variant,
    live_router,
    plan_engine,
    reached_routes,
    request_messages,
    request_needs,
    shared_capacity,
    upstreams,
)
from serving.utils import context as req_ctx
from tests.fixtures.experiments import (
    EXPERIMENT_ID,
    FakeRouteTable,
    FakeUpstream,
    engine_variant,
    experiment,
    fake_adapter,
    frames,
    prompt_variant,
)

_EMPTY = Inventory(routes={}, serves_users=frozenset(), user_upstreams={})


@pytest.mark.parametrize(
    ("config", "needs", "gap"),
    [
        ({}, RequestNeeds(), None),
        ({"supports_tools": False}, RequestNeeds(tools=True), "tools"),
        ({"supports_tools": False}, RequestNeeds(), None),
        (
            {"supports_structured_output": False},
            RequestNeeds(structured_output=True),
            "structured_output",
        ),
        ({}, RequestNeeds(modalities=frozenset({"image"})), "modalities"),
        (
            {"input_modalities": ["text", "image"]},
            RequestNeeds(modalities=frozenset({"text", "image"})),
            None,
        ),
        # A route that names no modalities takes text only.
        ({"input_modalities": None}, RequestNeeds(modalities=frozenset({"text"})), None),
        ({"context_length": 1000}, RequestNeeds(context_tokens=1001), "context_window"),
        ({"context_length": 1000}, RequestNeeds(context_tokens=1000), None),
        # An unknown window is no limit.
        ({"context_length": None}, RequestNeeds(context_tokens=10**9), None),
        ({"context_length": 0}, RequestNeeds(context_tokens=10**9), None),
        # A route an admission process answers serves streams only.
        ({"admission": object()}, RequestNeeds(streams=False), "stream_mode"),
        ({"admission": object()}, RequestNeeds(streams=True), None),
    ],
)
def test_the_capability_gap_names_what_the_route_lacks(config, needs, gap):
    assert capability_gap(fake_adapter(**config), needs) == gap


def test_a_route_draws_on_its_engine_its_keys_or_its_origin():
    engine = fake_adapter(base_url="http://10.0.0.5:8000/v1", deployment_type="self_hosted")
    assert upstreams(engine) == frozenset({"engine:10.0.0.5:8000"})
    keyed = fake_adapter(api_key="sk-a", api_keys=["sk-b", " "])
    assert len(upstreams(keyed)) == 2
    assert all(label.startswith("key:") for label in upstreams(keyed))
    assert upstreams(keyed) & upstreams(fake_adapter(api_key="sk-a"))
    keyless = fake_adapter(api_key=None)
    assert upstreams(keyless) == frozenset({"origin:candidate.example.test:443"})


def _route(route_id: str, weight: float, *, model_id: str = "chat-b", **config) -> Route:
    return Route(
        model_id=model_id,
        route_id=route_id,
        endpoint_id=f"{model_id}:{route_id}",
        adapter=fake_adapter(**config),
        weight=weight,
        exclusion=None,
    )


def test_a_model_target_reaches_every_live_single_endpoint_route():
    target = EngineTarget(mode="route", model="chat-b", route_id=None)
    live, off = _route("a", 1.0), _route("b", 0.0)
    hedged = dataclasses.replace(_route("c", 1.0))
    hedged.adapter.reports_leg_outcomes = True
    reached, problem = reached_routes(target, [live, off, hedged], _EMPTY)
    assert problem is None
    assert reached == [live]
    reached, problem = reached_routes(target, [off], _EMPTY)
    assert reached == []
    assert problem is not None


def test_a_route_target_names_one_usable_route():
    def reach(route_id: str, *routes: Route):
        return reached_routes(EngineTarget("route", "chat-b", route_id), list(routes), _EMPTY)

    candidate = _route("candidate", 0.0)
    assert reach("candidate", candidate) == ([candidate], None)
    assert "no route" in reach("other", candidate)[1]
    assert "Several" in reach("candidate", candidate, _route("candidate", 1.0))[1]
    disabled = dataclasses.replace(candidate, exclusion="admin_disabled")
    assert reach("candidate", disabled)[1] == "The target route is disabled"
    off = dataclasses.replace(candidate, exclusion=EXCLUSION_PROVIDER_DISABLED)
    assert reach("candidate", off)[1] == "The target route's provider is disabled"
    hedged = _route("candidate", 0.0)
    hedged.adapter.reports_leg_outcomes = True
    assert "several endpoints" in reach("candidate", hedged)[1]
    # A lab route serves batch work only, so no shadow may be sent to it.
    lab = _route("candidate", 0.0, route_metadata={"lab_machine": "box-a"})
    assert reach("candidate", lab)[1] == (
        "The target route is a lab machine's, which serves batch work only"
    )


def test_a_router_target_is_admin_only_owns_its_endpoints_and_has_a_live_route():
    target = EngineTarget(mode="router", model="lab")
    lab = _route("one", 1.0, model_id="lab")
    users = Inventory(
        routes={}, serves_users=frozenset({"lab"}), user_upstreams={}, user_endpoint_ids=frozenset()
    )
    assert "only administrators" in reached_routes(target, [lab], users)[1]
    shared = Inventory(
        routes={},
        serves_users=frozenset({"chat-a"}),
        user_upstreams={},
        user_endpoint_ids=frozenset({"lab:one"}),
    )
    reached, problem = reached_routes(target, [lab], shared)
    assert reached == []
    assert "'lab:one'" in problem
    assert (
        "weight above 0" in reached_routes(target, [_route("one", 0.0, model_id="lab")], _EMPTY)[1]
    )
    assert reached_routes(target, [lab, _route("two", 0.0, model_id="lab")], _EMPTY) == (
        [lab],
        None,
    )


def test_shared_capacity_is_a_user_route_or_a_shared_upstream():
    target = _route("candidate", 0.0, api_key="sk-own")
    user = _route("prod", 1.0, model_id="chat-a", api_key="sk-users")
    table = {"chat-a": [user], "chat-b": [target]}
    users = {upstream: frozenset({id(user.adapter)}) for upstream in upstreams(user.adapter)}
    inventory = Inventory(routes=table, serves_users=frozenset({"chat-a"}), user_upstreams=users)
    assert shared_capacity([target], inventory) is None
    sharing = _route("candidate", 0.0, api_key="sk-users")
    assert shared_capacity([sharing], inventory) is not None
    # A live route of a model users reach is theirs.
    assert shared_capacity([user], inventory) is not None


def _upstream(endpoint_id: str, **config) -> FakeUpstream:
    return FakeUpstream(endpoint_id, route_id=endpoint_id.split(":")[1], **config)


def test_the_inventory_knows_which_models_serve_users_and_what_their_routes_use():
    prod, candidate = _upstream("chat-a:prod"), _upstream("chat-a:candidate", api_key="sk-cand")
    lab = _upstream("lab:one", api_key="sk-lab")
    table = FakeRouteTable(
        {"chat-a": [(prod, 1.0), (candidate, 0.0)], "lab": [(lab, 1.0)]}, roles={"lab": "admin"}
    )
    inventory = build_inventory(table, {})
    assert inventory.serves_users == frozenset({"chat-a"})
    # Every route of a model users reach keeps routing state users depend on,
    # whatever its weight; only live ones draw on users' capacity.
    assert inventory.user_endpoint_ids == frozenset({"chat-a:prod", "chat-a:candidate"})
    assert set(inventory.user_upstreams) == set(upstreams(prod))
    assert [route.route_id for route in inventory.routes["chat-a"]] == ["prod", "candidate"]
    # A stored override wins; one naming no role fails closed, as admin-only.
    assert build_inventory(table, {"lab": "free"}).serves_users == frozenset({"chat-a", "lab"})
    assert build_inventory(table, {"chat-a": "bogus"}).serves_users == frozenset()


def test_a_lab_routes_engine_counts_as_users_capacity_though_it_weighs_0():
    prod = _upstream("chat-a:prod")
    box = _upstream("chat-a:box", base_url="http://10.0.0.7:8000/v1", api_key=None)
    box.config.route_metadata = {"route_id": "box", "lab_machine": "box-a"}
    # Another model's route on the same engine as the lab route.
    other = _upstream("lab:one", base_url="http://10.0.0.7:8000/v1", api_key=None)
    table = FakeRouteTable(
        {"chat-a": [(prod, 1.0), (box, 0.0)], "lab": [(other, 1.0)]}, roles={"lab": "admin"}
    )
    inventory = build_inventory(table, {})
    assert upstreams(box) <= set(inventory.user_upstreams)
    [target] = inventory.routes["lab"]
    assert "shares a provider key or an engine" in shared_capacity([target], inventory)


def test_a_sample_checks_the_source_and_the_target_against_the_inventory():
    prod, candidate = _upstream("chat-a:prod"), _upstream("chat-a:candidate", api_key="sk-cand")
    table = FakeRouteTable({"chat-a": [(prod, 1.0), (candidate, 0.0)]})
    inventory = build_inventory(table, {})

    def check(**changes):
        return check_variant(table, experiment(**changes), inventory, text_storage=False)

    ok = check(variant=engine_variant(route_id="candidate"))
    assert ok.problem is None
    assert ok.endpoints == ("chat-a:candidate",)
    assert [route.endpoint_id for route in ok.routes] == ["chat-a:candidate"]
    assert check(source_model="gone").problem == "The source model 'gone' does not exist"
    assert check(variant=engine_variant(model="gone")).problem == (
        "The target model 'gone' does not exist"
    )
    # The users' own route serves users: refused unless shared capacity is allowed.
    users = check(variant=engine_variant(route_id="prod"))
    assert "already serves users" in users.problem
    assert users.routes == ()
    assert (
        check(variant=engine_variant(route_id="prod"), allow_shared_capacity=True).problem is None
    )


def test_a_prompt_variant_on_the_sources_own_routes_shares_the_users_capacity():
    prod, candidate = _upstream("chat-a:prod"), _upstream("chat-a:candidate", api_key="sk-cand")
    table = FakeRouteTable({"chat-a": [(prod, 1.0), (candidate, 0.0)]})
    inventory = build_inventory(table, {})
    own = prompt_variant(user="Be concise.", route_id=None)

    refused = check_variant(table, experiment(variant=own), inventory, text_storage=False)
    shared = experiment(variant=own, allow_shared_capacity=True)
    allowed = check_variant(table, shared, inventory, text_storage=False)

    # The prompt differs, so the users' own routes are a comparison, but they serve users.
    assert "already serves users" in refused.problem
    assert allowed.problem is None
    assert allowed.endpoints == ("chat-a:prod",)
    plan = plan_engine(shared, allowed, "unit", RequestNeeds(), router=None, registry=None)
    assert (plan.route.endpoint_id, plan.decline) == ("chat-a:prod", None)


def test_the_messages_a_request_is_served_with_are_read_per_surface():
    chat = {"model": "m", "messages": [{"role": "user", "content": "hi"}, "junk"]}
    assert request_messages("chat", chat) == ([{"role": "user", "content": "hi"}], chat)
    assert request_messages("chat", {"messages": "nope"})[0] == []
    legacy = {"model": "m", "prompt": "Once"}
    assert request_messages("completions", legacy, legacy_prompt=True)[0] == [
        {"role": "user", "content": "Once"}
    ]
    messages, params = request_messages(
        "responses",
        {"model": "m", "instructions": "Be brief", "input": "hello", "max_output_tokens": 9},
    )
    assert messages[0] == {"role": "system", "content": "Be brief"}
    assert messages[-1]["role"] == "user"
    assert params["max_tokens"] == 9


def test_what_a_request_needs_of_its_route():
    plain = request_needs([{"role": "user", "content": "hello " * 100}], {}, streams=False)
    assert (plain.tools, plain.structured_output, plain.modalities, plain.streams) == (
        False,
        False,
        frozenset(),
        False,
    )
    assert plain.context_tokens > 0
    image = [
        {
            "role": "user",
            "content": [{"type": "image_url", "image_url": {"url": "https://x.test/a.png"}}],
        }
    ]
    asks = request_needs(
        image,
        {
            "tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "s", "schema": {}}},
        },
        streams=True,
    )
    assert asks.tools and asks.structured_output and asks.streams
    assert "image" in asks.modalities
    # A response_format that is no object asks for nothing.
    assert not request_needs([], {"response_format": "json"}, streams=True).structured_output


def _check(*routes: Route):
    return SimpleNamespace(problem=None, routes=routes)


def test_a_route_target_plans_its_route_or_declines():
    route = _route("candidate", 0.0)
    value = experiment(variant=engine_variant(model="chat-b", route_id="candidate"))
    plan = plan_engine(value, _check(route), "unit", RequestNeeds(), router=None, registry=None)
    assert (plan.route, plan.target_key, plan.decline) == (route, "chat-b:candidate", None)
    gap = plan_engine(
        value, _check(route), "unit", RequestNeeds(context_tokens=10**6), router=None, registry=None
    )
    assert (gap.route, gap.decline) == (route, "capability")
    gone = plan_engine(
        value,
        SimpleNamespace(problem="The target route is disabled", routes=()),
        "unit",
        RequestNeeds(),
        router=None,
        registry=None,
    )
    assert (gone.decline, gone.target_key) == ("target_unavailable", "model:chat-b")


def test_a_model_target_picks_among_capable_routes_by_weight_and_unit():
    value = experiment(variant=engine_variant(model="chat-b", route_id=None))
    small, large = _route("small", 1.0, context_length=100), _route("large", 1.0)
    needs = RequestNeeds(context_tokens=1000)
    picks = {
        plan_engine(
            value, _check(small, large), f"u{n}", needs, router=None, registry=None
        ).route.route_id
        for n in range(20)
    }
    assert picks == {"large"}
    # One unit keeps to one route.
    first = plan_engine(
        value, _check(small, large), "u1", RequestNeeds(), router=None, registry=None
    )
    again = plan_engine(
        value, _check(small, large), "u1", RequestNeeds(), router=None, registry=None
    )
    assert first.route == again.route
    assert first.target_key == first.route.endpoint_id
    none = plan_engine(
        value, _check(small), "u1", RequestNeeds(context_tokens=10**6), router=None, registry=None
    )
    assert (none.decline, none.target_key) == ("capability", "model:chat-b")


class _Registry:
    def __init__(self, routers=None, names=None, *, fails: bool = False) -> None:
        self.routers = routers or {}
        self.names = names or {}
        self.fails = fails

    def get_cached_router(self, model_id):
        if self.fails:
            raise RuntimeError("registry broken")
        return self.routers.get(model_id)

    def get_router_name(self, model_id):
        return self.names.get(model_id, "routewise")


def test_the_live_router_of_a_model_is_its_cached_one_or_the_shared_fixed_router():
    shared, own = object(), object()
    assert live_router(shared, None, "lab") is shared
    assert live_router(shared, _Registry({"lab": own}), "lab") is own
    assert live_router(shared, _Registry(names={"lab": "fixed"}), "lab") is shared
    # A router the registry has not built is never built for a shadow.
    assert live_router(shared, _Registry(), "lab") is None
    assert live_router(shared, _Registry(fails=True), "lab") is None


def test_a_router_target_plans_the_models_own_router_or_declines():
    value = experiment(variant=engine_variant(mode="router", model="lab", route_id=None))
    lab_router = object()
    registry = _Registry({"lab": lab_router})
    route = _route("one", 1.0, model_id="lab", context_length=100)
    plan = plan_engine(value, _check(route), "u", RequestNeeds(), router=None, registry=registry)
    assert (plan.router, plan.route, plan.target_key) == (lab_router, None, "router:lab")
    assert plan_engine(
        value, _check(route), "u", RequestNeeds(context_tokens=1000), router=None, registry=registry
    ).decline == ("capability")
    assert plan_engine(
        value, _check(route), "u", RequestNeeds(), router=None, registry=_Registry()
    ).decline == ("target_unavailable")
    assert plan_engine(
        value,
        SimpleNamespace(problem="not admin-only", routes=()),
        "u",
        RequestNeeds(),
        router=None,
        registry=registry,
    ).decline == ("target_unavailable")


def test_a_dispatch_needs_somewhere_to_send():
    route = _route("candidate", 0.0)
    for plan in (
        ServingPlan("chat-b", "k", decline="capability", route=route),
        ServingPlan("chat-b", "k"),
        ServingPlan("chat-b", "k", route=route, router=object()),
    ):
        with pytest.raises(ValueError):
            EngineDispatch(plan, experiment_id=EXPERIMENT_ID)


def _route_plan(upstream: FakeUpstream, *, model_id: str = "chat-b") -> ServingPlan:
    route = Route(
        model_id=model_id,
        route_id="candidate",
        endpoint_id=upstream.config.endpoint_id,
        adapter=upstream,
        weight=0.0,
        exclusion=None,
    )
    return ServingPlan(model_id, route.endpoint_id, route=route)


async def test_a_route_dispatch_names_the_target_and_its_price_and_moves_the_session():
    upstream = _upstream("chat-b:candidate", base_url="https://b.example.test/v1")
    upstream.answer = {**upstream.answer, "_routing": {"provider": "kept"}}
    dispatch = EngineDispatch(_route_plan(upstream), experiment_id=EXPERIMENT_ID)
    options = RoutingRequestOptions(endpoint_scope=frozenset({"chat-a:batch"}))
    reply = await dispatch.chat_completion(
        "chat-a",
        [{"role": "user", "content": "Hi"}],
        session_id="conv-1",
        request_id="shd_1",
        routing_options=options,
    )
    [call] = upstream.calls
    # Router controls never reach an adapter; the session is the experiment's own.
    assert "routing_options" not in call["params"]
    assert call["params"]["session_id"] == namespaced(EXPERIMENT_ID, "conv-1")
    assert call["params"]["request_id"] == "shd_1"
    # The call runs as the target model's, on the target's provider.
    assert (call["context"]["model"], call["context"]["provider"]) == ("chat-b", "chat-b")
    routing = reply["_routing"]
    assert routing["endpoint_id"] == "chat-b:candidate"
    assert routing["base_url"] == "https://b.example.test/v1"
    assert routing["pricing"] == {"prompt": "1.0", "completion": "2.0"}
    # What the reply already said of itself stays.
    assert routing["provider"] == "kept"
    assert dispatch.calls == 1
    assert dispatch.target_error is None
    # No router chose the route: none learns from it.
    dispatch.record_observation(object())


async def test_a_route_dispatch_keeps_what_the_target_raised():
    failure = ConnectionError("refused")
    upstream = _upstream("chat-b:candidate", error=failure)
    dispatch = EngineDispatch(_route_plan(upstream), experiment_id=EXPERIMENT_ID)
    with pytest.raises(ConnectionError):
        await dispatch.chat_completion("chat-a", [{"role": "user", "content": "Hi"}])
    assert dispatch.target_error is failure
    assert failure._routing["endpoint_id"] == "chat-b:candidate"


async def test_a_route_stream_opens_with_the_targets_routing_and_closes_the_upstream():
    upstream = _upstream("chat-b:candidate", stream_frames=frames("B"))
    dispatch = EngineDispatch(_route_plan(upstream), experiment_id=EXPERIMENT_ID)
    stream = dispatch.stream_chat_completion("chat-a", [{"role": "user", "content": "Hi"}])
    # Nothing is sent before the stream is read.
    assert upstream.calls == []
    chunks = [chunk async for chunk in stream]
    assert '"endpoint_id": "chat-b:candidate"' in chunks[0]
    assert chunks[1:] == frames("B")
    assert upstream.closed == 1
    failing = _upstream("chat-b:candidate", stream_frames=frames("B"), error=ConnectionError("x"))
    dispatch = EngineDispatch(_route_plan(failing), experiment_id=EXPERIMENT_ID)
    with pytest.raises(ConnectionError):
        async for _ in dispatch.stream_chat_completion("chat-a", []):
            pass
    assert isinstance(dispatch.target_error, ConnectionError)
    assert failing.closed == 1


async def test_a_route_behind_an_admission_process_gets_the_target_models_terms():
    terms = object()
    asked: list[tuple] = []

    class Planner:
        def surface_plan(self, model_id, prefill, **kwargs):
            asked.append((model_id, prefill, kwargs))
            return SimpleNamespace(terms=terms)

    upstream = _upstream("chat-b:candidate", admission=object())
    dispatch = EngineDispatch(
        _route_plan(upstream),
        experiment_id=EXPERIMENT_ID,
        registry=_Registry({"chat-b": Planner()}),
    )
    await dispatch.chat_completion(
        "chat-a",
        [{"role": "user", "content": "Hi"}],
        session_id="conv-1",
        request_id="shd_1",
        tools=[{"type": "function"}],
    )
    [call] = upstream.calls
    assert call["context"][req_ctx.UPSTREAM_ADMISSION] is terms
    [(model_id, prefill, kwargs)] = asked
    assert model_id == "chat-b"
    assert prefill > 0
    assert kwargs["session_id"] == namespaced(EXPERIMENT_ID, "conv-1")
    assert kwargs["request_id"] == "shd_1"
    assert kwargs["asks"] == {"tools": [{"type": "function"}]}
    # Without a planner, a route is sent no terms.
    plain = _upstream("chat-b:candidate", admission=object())
    await EngineDispatch(
        _route_plan(plain), experiment_id=EXPERIMENT_ID, registry=_Registry()
    ).chat_completion("chat-a", [])
    assert req_ctx.UPSTREAM_ADMISSION not in plain.calls[0]["context"]


class _TargetRouter:
    def __init__(self, *, error: BaseException | None = None) -> None:
        self.error = error
        self.calls: list[tuple] = []
        self.observations: list[RoutingObservation] = []

    async def chat_completion(self, model_id, messages, **params):
        self.calls.append((model_id, params))
        if self.error is not None:
            raise self.error
        return {"choices": []}

    async def stream_chat_completion(self, model_id, messages, **params):
        self.calls.append((model_id, params))
        yield "data: [DONE]\n\n"
        if self.error is not None:
            raise self.error

    def record_observation(self, observation):
        self.observations.append(observation)


async def test_a_router_dispatch_sends_as_the_target_model_and_passes_it_the_observations():
    target = _TargetRouter()
    plan = ServingPlan("lab", "router:lab", router=target)
    dispatch = EngineDispatch(plan, experiment_id=EXPERIMENT_ID)
    options = RoutingRequestOptions(endpoint_scope=frozenset({"chat-a:batch"}), batch=True)
    await dispatch.chat_completion("chat-a", [], session_id="conv-1", routing_options=options)
    [(model_id, params)] = target.calls
    assert model_id == "lab"
    # A batch item's scope names the source model's routes, not the target's.
    assert params["routing_options"].endpoint_scope is None
    # Nor may its batch flag open the target's lab routes to the shadow.
    assert params["routing_options"].batch is False
    assert params["session_id"] == namespaced(EXPERIMENT_ID, "conv-1")
    assert [chunk async for chunk in dispatch.stream_chat_completion("chat-a", [])] == [
        "data: [DONE]\n\n"
    ]
    assert target.calls[1][0] == "lab"
    observation = RoutingObservation(
        model_id="chat-a",
        endpoint_id="lab:one",
        ttft_ms=1.0,
        total_latency_ms=2.0,
        token_count=3,
        success=True,
    )
    dispatch.record_observation(observation)
    assert [seen.model_id for seen in target.observations] == ["lab"]


async def test_a_router_dispatch_keeps_what_the_target_raised():
    failure = RuntimeError("router failed")
    dispatch = EngineDispatch(
        ServingPlan("lab", "router:lab", router=_TargetRouter(error=failure)),
        experiment_id=EXPERIMENT_ID,
    )
    with pytest.raises(RuntimeError):
        await dispatch.chat_completion("chat-a", [])
    assert dispatch.target_error is failure
    dispatch.target_error = None
    with pytest.raises(RuntimeError):
        async for _ in dispatch.stream_chat_completion("chat-a", []):
            pass
    assert dispatch.target_error is failure


# -- the Messages execution's dispatch ------------------------------------------------


def test_a_messages_target_sends_to_its_route_with_records_of_its_own():
    upstream = _upstream("chat-b:candidate")
    plan = _route_plan(upstream)
    target = MessagesTarget(plan, experiment_id=EXPERIMENT_ID)
    assert target.plan is plan
    assert target.adapter is upstream
    assert isinstance(target.health, ShadowHealth)
    assert isinstance(target.prefill, PrefillLoadTracker)
    assert target.target_error is None
    # Each shadow charges a tracker of its own, never a router's or another shadow's.
    assert MessagesTarget(plan, experiment_id=EXPERIMENT_ID).prefill is not target.prefill
    # The Messages execution calls no router, and a declined plan sends nothing.
    router_plan = ServingPlan("lab", "router:lab", router=object())
    declined = ServingPlan("chat-b", "chat-b:candidate", decline="capability")
    for unusable in (router_plan, declined):
        with pytest.raises(ValueError, match="needs a route"):
            MessagesTarget(unusable, experiment_id=EXPERIMENT_ID)


def test_a_shadows_health_registry_admits_every_dispatch_and_keeps_the_failure():
    health = ShadowHealth()
    health.ensure("chat-b:candidate")
    claim = health.begin_dispatch("chat-b:candidate")
    # A closed circuit's claim: no probe held, nothing to hand back.
    assert claim == DispatchClaim("chat-b:candidate")
    assert claim.probe_token is None
    health.end_dispatch(claim)
    health.end_dispatch(None)
    health.record_success("chat-b:candidate")
    assert health.target_error is None
    failure = ConnectionError("refused")
    health.record_failure("chat-b:candidate", reason="messages_exception", exc=failure)
    assert health.target_error is failure
    # A silent stream is recorded with no exception: it is kept as the chat path's.
    health.record_failure("chat-b:candidate", reason=MESSAGES_STREAM_IDLE, detail="no data")
    assert isinstance(health.target_error, UpstreamStreamIdleError)
    assert health.target_error.endpoint_id == "chat-b:candidate"
    health.record_failure("chat-b:candidate", reason="other", detail="what happened")
    assert isinstance(health.target_error, RuntimeError)
    assert str(health.target_error) == "what happened"


def test_a_messages_target_tells_an_admission_process_the_experiments_session():
    terms = SimpleNamespace(cloud_seconds=1.5)
    asked: list[tuple] = []

    class Planner:
        def surface_plan(self, model_id, prefill, **kwargs):
            asked.append((model_id, prefill, kwargs))
            return SimpleNamespace(terms=terms)

    upstream = _upstream("chat-b:candidate", admission="nimbus")
    target = MessagesTarget(
        _route_plan(upstream),
        experiment_id=EXPERIMENT_ID,
        registry=_Registry({"chat-b": Planner()}),
    )
    pushed = target.admission_terms(
        120,
        asks={"tools": [{"name": "t"}]},
        required_modalities=frozenset({"image"}),
        session_id="conv-1",
        request_id="shd_1",
    )
    assert pushed == admission_context(terms)
    [(model_id, prefill, kwargs)] = asked
    assert (model_id, prefill) == ("chat-b", 120)
    assert kwargs == {
        "asks": {"tools": [{"name": "t"}]},
        "required_modalities": frozenset({"image"}),
        "session_id": namespaced(EXPERIMENT_ID, "conv-1"),
        "request_id": "shd_1",
    }
    # No session declared, none sent; no planner or no process, no terms.
    target.admission_terms(
        1, asks={}, required_modalities=frozenset(), session_id=None, request_id="shd_2"
    )
    assert asked[-1][2]["session_id"] is None
    unplanned = MessagesTarget(
        _route_plan(upstream), experiment_id=EXPERIMENT_ID, registry=_Registry()
    )
    assert (
        unplanned.admission_terms(
            1, asks={}, required_modalities=frozenset(), session_id="c", request_id="r"
        )
        == {}
    )
    plain = MessagesTarget(
        _route_plan(_upstream("chat-b:candidate")),
        experiment_id=EXPERIMENT_ID,
        registry=_Registry({"chat-b": Planner()}),
    )
    calls = len(asked)
    assert (
        plain.admission_terms(
            1, asks={}, required_modalities=frozenset(), session_id="c", request_id="r"
        )
        == {}
    )
    assert len(asked) == calls
