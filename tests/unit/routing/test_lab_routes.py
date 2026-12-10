"""Lab routes serve batch work only (``routing.endpoints.is_lab_route``).

A lab route runs on a machine lent to batch work, whose people take its GPUs
back on demand. ``FixedRouter`` weighs it 0 for every dispatch that does not say
it is batch work (``RoutingRequestOptions.batch``) and for every reader of its
route table that is not a dispatch: interactive selection, its fallback walk,
``eligible_adapters``, the effective-route snapshot RouteWise and the hybrid
layer build from, and the weight report. Any truthy ``lab_machine`` counts, so a
typo can never turn a lab route into an interactive one.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from routing.endpoints import is_lab_route, lab_machine_for_adapter
from routing.protocols import RoutingRequestOptions
from routing.routers import EXCLUSION_BATCH_ONLY, AllCircuitsOpenError, FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

MODEL = "m"
CLOUD_ID = "m:cloud-api"
LAB_ID = "m:local-19301"
MESSAGES = [{"role": "user", "content": "hi"}]


def _cfg(endpoint_id: str, *, lab_machine: Any = None, provider: str = "p") -> ModelConfig:
    route_metadata = {} if lab_machine is None else {"lab_machine": lab_machine}
    return ModelConfig(
        id=MODEL,
        name=MODEL,
        provider=provider,
        base_url=f"http://{endpoint_id.split(':')[1]}.test/v1",
        endpoint_id=endpoint_id,
        route_metadata=route_metadata,
    )


class _Route(BaseAdapter):
    """An upstream that answers, or fails, and counts its calls."""

    def __init__(self, config: ModelConfig, *, fails: bool = False) -> None:
        super().__init__(config)
        self.calls = 0
        self.fails = fails

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        self.calls += 1
        if self.fails:
            raise RuntimeError("upstream broke")
        return self.format_response(content=self.config.endpoint_id, model=MODEL)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        self.calls += 1
        if self.fails:
            raise RuntimeError("upstream broke")
        yield self.format_stream_chunk(model=MODEL, content=self.config.endpoint_id)


def _cloud(**kwargs: Any) -> _Route:
    return _Route(_cfg(CLOUD_ID, provider="cloud"), **kwargs)


def _lab(lab_machine: Any = "lab-a", **kwargs: Any) -> _Route:
    return _Route(_cfg(LAB_ID, lab_machine=lab_machine, provider="lab"), **kwargs)


def _router(*adapters: tuple[BaseAdapter, float]) -> FixedRouter:
    router = FixedRouter()
    router.register_route(MODEL, list(adapters))
    return router


_BATCH = RoutingRequestOptions(endpoint_scope=frozenset({LAB_ID, CLOUD_ID}), batch=True)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        (False, None),
        ("lab-a", "lab-a"),
        # A typo is still a lab route, named by an id no switch can turn on.
        ("Lab A ", "Lab A "),
        (True, "invalid:bool"),
        (["lab-a"], "invalid:list"),
    ],
)
def test_any_truthy_lab_machine_makes_a_lab_route(value: Any, expected: str | None) -> None:
    adapter = _lab(value)
    assert lab_machine_for_adapter(adapter) == expected
    assert is_lab_route(adapter) is (expected is not None)


def test_interactive_selection_never_picks_a_lab_route_however_it_is_weighted() -> None:
    cloud, lab = _cloud(), _lab()
    router = _router((cloud, 0.001), (lab, 1000.0))

    picks = {router.select_adapter(MODEL) for _ in range(200)}

    assert picks == {cloud}


@pytest.mark.parametrize("lab_machine", ["lab-a", "Not A Valid Id", True])
async def test_an_interactive_request_never_falls_back_to_a_lab_route(lab_machine: Any) -> None:
    cloud, lab = _cloud(fails=True), _lab(lab_machine)
    router = _router((cloud, 1.0), (lab, 1.0))

    with pytest.raises(RuntimeError):
        await router.chat_completion(MODEL, MESSAGES)

    assert (cloud.calls, lab.calls) == (1, 0)


async def test_an_interactive_stream_never_falls_back_to_a_lab_route() -> None:
    cloud, lab = _cloud(fails=True), _lab()
    router = _router((cloud, 1.0), (lab, 1.0))

    with pytest.raises(RuntimeError):
        async for _chunk in router.stream_chat_completion(MODEL, MESSAGES):
            pass

    assert lab.calls == 0


async def test_a_model_with_only_lab_routes_has_no_interactive_route() -> None:
    lab = _lab()
    router = _router((lab, 1.0))

    with pytest.raises(AllCircuitsOpenError):
        await router.chat_completion(MODEL, MESSAGES)
    assert router.eligible_adapters(MODEL) == []
    assert lab.calls == 0


async def test_a_batch_dispatch_may_use_a_lab_route_and_fall_back_to_it() -> None:
    cloud, lab = _cloud(fails=True), _lab()
    router = _router((cloud, 1000.0), (lab, 0.001))

    response = await router.chat_completion(MODEL, MESSAGES, routing_options=_BATCH)

    assert response["choices"][0]["message"]["content"] == LAB_ID
    assert lab.calls == 1
    # The routing block a response carries never names the machine.
    assert response["_routing"]["endpoint_id"] == LAB_ID
    assert "lab_machine" not in str(response["_routing"])
    assert "lab-a" not in str(response["_routing"])


async def test_a_batch_dispatch_may_stream_from_a_lab_route() -> None:
    lab = _lab()
    router = _router((_cloud(), 0.001), (lab, 1000.0))
    options = RoutingRequestOptions(endpoint_scope=frozenset({LAB_ID}), batch=True)

    chunks = [
        chunk
        async for chunk in router.stream_chat_completion(MODEL, MESSAGES, routing_options=options)
    ]

    assert chunks and lab.calls == 1


def test_batch_without_the_flag_sees_the_lab_route_at_weight_0() -> None:
    """The batch range alone is not enough: only the flag lets a lab route be picked."""
    lab = _lab()
    router = _router((_cloud(), 1.0), (lab, 1.0))
    scope = frozenset({LAB_ID})

    with pytest.raises(AllCircuitsOpenError):
        router.select_adapter(MODEL, endpoint_scope=scope)
    assert router.select_adapter(MODEL, endpoint_scope=scope, batch=True) is lab
    assert router.eligible_adapters(MODEL, endpoint_scope=scope) == []
    assert [a for a, _ in router.eligible_adapters(MODEL, endpoint_scope=scope, batch=True)] == [
        lab
    ]


def test_the_effective_route_snapshot_weighs_a_lab_route_0() -> None:
    cloud, lab = _cloud(), _lab()
    router = _router((cloud, 1.0), (lab, 3.0))

    (effective,) = router.iter_effective_routes()

    weights = dict(effective.adapters)
    assert weights[lab] == 0.0
    assert weights[cloud] > 0.0


def test_routewise_builds_no_candidate_for_a_lab_route() -> None:
    from routing.routewise.candidates import build_provider_candidates

    cloud, lab = _cloud(), _lab()
    router = _router((cloud, 1.0), (lab, 1.0))

    (effective,) = router.iter_effective_routes()
    candidates = build_provider_candidates(MODEL, effective.adapters)

    assert [candidate.adapter for candidate in candidates] == [cloud]


def test_the_hybrid_policy_never_plans_a_lab_route_even_for_a_batch_range() -> None:
    from routing.policies import FixedPolicy

    cloud, lab = _cloud(), _lab()
    router = _router((cloud, 1.0), (lab, 1000.0))
    policy = FixedPolicy(compute=router, local_scope=frozenset({LAB_ID}))
    options = RoutingRequestOptions(endpoint_scope=frozenset({LAB_ID, CLOUD_ID}), batch=True)

    for _ in range(20):
        decision = policy.select_backend(MODEL, MESSAGES, routing_options=options)
        assert decision.target.endpoint_id == CLOUD_ID
    assert policy.fallback_attempts(MODEL, MESSAGES, decision, routing_options=options) == ()


def test_the_weight_report_names_a_lab_route_batch_only_and_the_boot_log_stays_quiet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cloud, lab = _cloud(), _lab()
    router = _router((cloud, 1.0), (lab, 1.0))

    (fact,) = router.get_route_exclusions()
    assert (fact["endpoint_id"], fact["reasons"]) == (LAB_ID, [EXCLUSION_BATCH_ONLY])
    assert "lab_machine" not in str(router.get_provider_status())

    with caplog.at_level(logging.INFO, logger="routing.routers"):
        router.log_route_weight_divergence()
    assert not [record for record in caplog.records if "Route" in record.getMessage()]
