"""What a target's routes lack for a request, and what capacity they draw on.

The checks a save shares with each copy are exercised through the Admin API in
``test_admin_traffic_mirrors.py``; these cover what only the data plane uses.
"""

from __future__ import annotations

import pytest

from serving.config.traffic_mirrors import MirrorTarget
from serving.mirroring.targets import (
    Inventory,
    RequestNeeds,
    Route,
    capability_gap,
    reached_routes,
    shared_capacity,
    upstreams,
)
from tests.fixtures.traffic_mirror import fake_adapter, mirror_test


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


def test_a_route_target_without_a_route_reaches_every_live_route():
    test = mirror_test(target=MirrorTarget(mode="route", model="chat-b", route_id=None))
    live, off = _route("a", 1.0), _route("b", 0.0)
    reached, problem = reached_routes(test, [live, off], frozenset())
    assert problem is None
    assert reached == [live]
    reached, problem = reached_routes(test, [off], frozenset())
    assert reached == []
    assert problem is not None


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
