"""The "nothing admitted" error names every endpoint with the reason it was passed over.

Production incident shape: ``glm-5.3-flash`` has an image-capable cloud route
(zai), two text-only routes (a local vLLM server and ollama) and an
image-capable staging canary at weight 0. An image request with zai's breaker
open failed with "All provider circuits are open ... ['...:zai-api',
'...:staging-api']": the muted canary was reported as an open circuit, and the
local server -- filtered out for modality -- was not mentioned at all, so it
read as missing. The error type and its 503 disposition are a contract callers
and alerting key on; only the message changes.

One case is not an outage at all: no enabled route accepts the request's media,
because none declares them or every one that does is at weight 0. Nothing there
recovers on its own, so a selection over the model's whole route raises
``UnsupportedInputModalityError``, which the surfaces answer 400 (issue #2061).
A scoped selection -- a pool, a batch range, an exact dispatch -- keeps
``AllCircuitsOpenError``, the refusal its caller moves on from.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import pytest

from routing.backends import LocalBackend
from routing.endpoint_health import EndpointHealthRegistry, _CircuitState
from routing.protocols import RoutingRequestOptions
from routing.routers import (
    AllCircuitsOpenError,
    FixedRouter,
    TargetUnavailableError,
    UnsupportedInputModalityError,
)
from routing.routewise.config import RouteWiseConfig
from routing.routewise.decisions import RoutingTrace
from routing.routewise.router import RouteWiseRouter
from serving.adapters.base import BaseAdapter, ModelConfig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_MODEL_ID = "glm-5.3-flash"
_ZAI = f"{_MODEL_ID}:zai-api"
_LOCAL = f"{_MODEL_ID}:local-8200"
_OLLAMA = f"{_MODEL_ID}:local-11434"
_STAGING = f"{_MODEL_ID}:staging-api"
_LOCAL_POOL = "local-pool"
_MESSAGES = [{"role": "user", "content": "hello"}]
_IMAGE = RoutingRequestOptions(required_modalities=frozenset({"image"}))
_TEXT_AND_IMAGE = ["text", "image"]


class _RecordingAdapter(BaseAdapter):
    """Adapter that counts calls; none of these tests may reach one."""

    def __init__(self, config: ModelConfig) -> None:
        super().__init__(config)
        self.calls = 0

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> dict:
        self.calls += 1
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[str, None]:
        self.calls += 1
        yield "data: [DONE]\n\n"


def _adapter(
    endpoint_id: str,
    *,
    provider: str,
    input_modalities: list[str] | None = None,
    **config: Any,
) -> _RecordingAdapter:
    return _RecordingAdapter(
        ModelConfig(
            id=_MODEL_ID,
            name=_MODEL_ID,
            provider=provider,
            base_url=f"https://{provider}.example/v1",
            endpoint_id=endpoint_id,
            pricing={"prompt": "1", "completion": "1"},
            input_modalities=input_modalities or ["text"],
            **config,
        )
    )


def _open_circuit(registry: EndpointHealthRegistry, endpoint_id: str) -> None:
    registry.ensure(endpoint_id)
    circuit = registry._circuits[endpoint_id]
    circuit.state = _CircuitState.OPEN
    circuit.last_opened = time.perf_counter()


class _DisabledProviders:
    def __init__(self, *providers: str) -> None:
        self._disabled = set(providers)

    def is_disabled(self, provider: str) -> bool:
        return provider in self._disabled


# ---------------------------------------------------------------------------
# FixedRouter
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("muted_by", ["configured_weight", "admin_disabled"])
async def test_fixed_reports_a_weight_0_route_apart_from_an_open_circuit(muted_by: str) -> None:
    zai = _adapter(_ZAI, provider="zai")
    staging = _adapter(_STAGING, provider="staging")
    router = FixedRouter()
    if muted_by == "admin_disabled":
        router.register_route(_MODEL_ID, [(zai, 1.0), (staging, 1.0)])
        router.disabled_provider_resolver = _DisabledProviders("staging")
    else:
        router.register_route(_MODEL_ID, [(zai, 1.0), (staging, 0.0)])
    _open_circuit(router.endpoint_health_registry, _ZAI)

    with pytest.raises(AllCircuitsOpenError) as raised:
        await router.chat_completion(_MODEL_ID, _MESSAGES)

    assert str(raised.value) == (
        f"No admissible route for model {_MODEL_ID}: {_ZAI}=circuit_open, {_STAGING}=weight_0"
    )
    assert zai.calls == 0
    assert staging.calls == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fixed_never_admits_a_nan_weight() -> None:
    """``weight <= 0`` is false for NaN; selection must keep refusing it anyway."""
    zai = _adapter(_ZAI, provider="zai")
    staging = _adapter(_STAGING, provider="staging")
    router = FixedRouter()
    # A NaN anywhere makes the normalizing sum NaN, so every weight becomes NaN.
    router.register_route(_MODEL_ID, [(zai, float("nan")), (staging, 0.0)])

    with pytest.raises(AllCircuitsOpenError) as raised:
        await router.chat_completion(_MODEL_ID, _MESSAGES)

    assert str(raised.value) == (
        f"No admissible route for model {_MODEL_ID}: {_ZAI}=weight_0, {_STAGING}=weight_0"
    )
    assert zai.calls == 0
    assert staging.calls == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fixed_image_request_names_the_text_only_routes_it_filtered_out() -> None:
    zai = _adapter(_ZAI, provider="zai", input_modalities=_TEXT_AND_IMAGE)
    local = _adapter(_LOCAL, provider="local")
    ollama = _adapter(_OLLAMA, provider="ollama")
    staging = _adapter(_STAGING, provider="staging", input_modalities=_TEXT_AND_IMAGE)
    router = FixedRouter()
    router.register_route(_MODEL_ID, [(zai, 1.0), (local, 1.0), (ollama, 1.0), (staging, 0.0)])
    _open_circuit(router.endpoint_health_registry, _ZAI)

    with pytest.raises(AllCircuitsOpenError) as raised:
        await router.chat_completion(_MODEL_ID, _MESSAGES, routing_options=_IMAGE)

    assert str(raised.value) == (
        f"No admissible route for model {_MODEL_ID}: {_ZAI}=circuit_open, {_STAGING}=weight_0; "
        f"filtered out for input modalities ['image']: {_LOCAL}, {_OLLAMA}"
    )
    assert [adapter.calls for adapter in (zai, local, ollama, staging)] == [0, 0, 0, 0]

    # The same route still serves text: the local server was filtered, not lost.
    response = await router.chat_completion(_MODEL_ID, _MESSAGES)
    assert response["_routing"]["endpoint_id"] in {_LOCAL, _OLLAMA}


@pytest.mark.unit
def test_fixed_reports_an_endpoint_this_request_already_passed_over_as_excluded() -> None:
    zai = _adapter(_ZAI, provider="zai")
    local = _adapter(_LOCAL, provider="local")
    router = FixedRouter()
    router.register_route(_MODEL_ID, [(zai, 1.0), (local, 1.0)])
    _open_circuit(router.endpoint_health_registry, _ZAI)

    with pytest.raises(AllCircuitsOpenError) as raised:
        router._select_adapter(_MODEL_ID, exclude={_LOCAL})

    assert str(raised.value) == (
        f"No admissible route for model {_MODEL_ID}: {_ZAI}=circuit_open, {_LOCAL}=excluded"
    )


@pytest.mark.unit
def test_fixed_no_route_for_the_modality_names_the_routes_it_filtered_out() -> None:
    router = FixedRouter()
    router.register_route(
        _MODEL_ID,
        [(_adapter(_LOCAL, provider="local"), 1.0), (_adapter(_OLLAMA, provider="ollama"), 1.0)],
    )

    with pytest.raises(UnsupportedInputModalityError) as raised:
        router._select_adapter(_MODEL_ID, required_modalities=frozenset({"image"}))

    assert str(raised.value) == (
        f"No route for model {_MODEL_ID} accepts input modalities ['image']: "
        f"filtered out {_LOCAL}, {_OLLAMA}"
    )
    # What a client may be told is carried apart from the endpoint ids.
    assert (raised.value.model_id, raised.value.modalities) == (_MODEL_ID, frozenset({"image"}))


def _text_route_and_muted_image_route(muted_by: str) -> tuple[FixedRouter, list[_RecordingAdapter]]:
    """The issue's repro: a text-only route at weight 1, the only image route at weight 0."""
    local = _adapter(_LOCAL, provider="local")
    zai = _adapter(_ZAI, provider="zai", input_modalities=_TEXT_AND_IMAGE)
    router = FixedRouter()
    if muted_by == "admin_disabled":
        router.register_route(_MODEL_ID, [(local, 1.0), (zai, 1.0)])
        router.disabled_provider_resolver = _DisabledProviders("zai")
    else:
        router.register_route(_MODEL_ID, [(local, 1.0), (zai, 0.0)])
    return router, [local, zai]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["chat", "stream"])
@pytest.mark.parametrize("muted_by", ["configured_weight", "admin_disabled"])
async def test_fixed_image_route_at_weight_0_is_the_requests_problem_not_an_outage(
    muted_by: str, stream: bool
) -> None:
    router, adapters = _text_route_and_muted_image_route(muted_by)

    with pytest.raises(UnsupportedInputModalityError) as raised:
        if stream:
            async for _chunk in router.stream_chat_completion(
                _MODEL_ID, _MESSAGES, routing_options=_IMAGE
            ):
                pass
        else:
            await router.chat_completion(_MODEL_ID, _MESSAGES, routing_options=_IMAGE)

    assert str(raised.value) == (
        f"No enabled route for model {_MODEL_ID} accepts input modalities ['image']: "
        f"{_ZAI}=weight_0; filtered out for input modalities ['image']: {_LOCAL}"
    )
    assert raised.value.modalities == frozenset({"image"})
    assert [adapter.calls for adapter in adapters] == [0, 0]
    assert router.accepts_input_modalities(_MODEL_ID, frozenset({"image"})) is False

    # Text still goes to the enabled route.
    response = await router.chat_completion(_MODEL_ID, _MESSAGES)
    assert response["_routing"]["endpoint_id"] == _LOCAL


@pytest.mark.unit
@pytest.mark.parametrize(
    "scope",
    [
        pytest.param({"endpoint_scope": frozenset({_LOCAL})}, id="pool-without-the-image-route"),
        pytest.param({"endpoint_scope": frozenset({_LOCAL, _ZAI})}, id="pool-with-it-muted"),
        pytest.param({"preferred_endpoint_id": _ZAI, "require_target": True}, id="exact-dispatch"),
    ],
)
def test_fixed_scoped_selection_keeps_the_refusal_its_caller_moves_on_from(
    scope: dict[str, Any],
) -> None:
    router, _adapters = _text_route_and_muted_image_route("configured_weight")

    with pytest.raises(AllCircuitsOpenError):
        router._select_adapter(_MODEL_ID, required_modalities=frozenset({"image"}), **scope)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_pool_without_the_image_route_refuses_so_its_composition_moves_on() -> None:
    local = _adapter(_LOCAL, provider="local")
    zai = _adapter(_ZAI, provider="zai", input_modalities=_TEXT_AND_IMAGE)
    router = FixedRouter()
    router.register_route(_MODEL_ID, [(local, 1.0), (zai, 1.0)])
    pool = LocalBackend(router, endpoint_scope={_LOCAL}, model_scope={_MODEL_ID})

    with pytest.raises(AllCircuitsOpenError):
        await pool.chat_completion(_MODEL_ID, _MESSAGES, routing_options=_IMAGE)

    # The model's whole route has one, and serves the request there.
    response = await router.chat_completion(_MODEL_ID, _MESSAGES, routing_options=_IMAGE)
    assert response["_routing"]["endpoint_id"] == _ZAI
    assert (local.calls, zai.calls) == (0, 1)


# ---------------------------------------------------------------------------
# RouteWiseRouter
# ---------------------------------------------------------------------------


def _routewise(
    adapters: list[_RecordingAdapter],
    *,
    weights: list[float] | None = None,
    disabled: tuple[str, ...] = (),
) -> RouteWiseRouter:
    table = FixedRouter()
    table.register_route(
        _MODEL_ID, list(zip(adapters, weights or [1.0] * len(adapters), strict=True))
    )
    if disabled:
        table.disabled_provider_resolver = _DisabledProviders(*disabled)
    return RouteWiseRouter(
        route_table=table,
        config=RouteWiseConfig(budget_alpha=0.0, fallback_mode="policy", random_seed=0),
    )


def _busy_local() -> _RecordingAdapter:
    return _adapter(
        _LOCAL,
        provider="local",
        provider_type="concurrency",
        concurrency={"limit": 1},
        concurrency_pool=_LOCAL_POOL,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_routewise_open_circuit_does_not_hide_a_capacity_refused_local() -> None:
    local = _busy_local()
    zai = _adapter(_ZAI, provider="zai")
    router = _routewise([local, zai])
    pool = router.concurrency_pools[_LOCAL_POOL]
    assert pool.try_acquire()
    _open_circuit(router._health_registry, _ZAI)

    try:
        with pytest.raises(AllCircuitsOpenError) as raised:
            await router.chat_completion(_MODEL_ID, _MESSAGES)
    finally:
        pool.release()

    assert str(raised.value) == (
        f"No admissible route for model {_MODEL_ID}: {_LOCAL}=no_capacity, {_ZAI}=circuit_open"
    )
    assert local.calls == 0
    assert zai.calls == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_routewise_capacity_only_keeps_its_disposition_and_names_the_filtered_routes() -> (
    None
):
    local = _adapter(
        _LOCAL,
        provider="local",
        input_modalities=_TEXT_AND_IMAGE,
        provider_type="concurrency",
        concurrency={"limit": 1},
        concurrency_pool=_LOCAL_POOL,
    )
    ollama = _adapter(_OLLAMA, provider="ollama")
    router = _routewise([local, ollama])
    pool = router.concurrency_pools[_LOCAL_POOL]
    assert pool.try_acquire()

    try:
        with pytest.raises(TargetUnavailableError) as raised:
            await router.chat_completion(_MODEL_ID, _MESSAGES, routing_options=_IMAGE)
    finally:
        pool.release()

    assert str(raised.value) == (
        f"no candidate for model {_MODEL_ID} has capacity right now: {_LOCAL}=no_capacity; "
        f"filtered out for input modalities ['image']: {_OLLAMA}"
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_routewise_image_request_names_the_text_only_routes_it_filtered_out() -> None:
    zai = _adapter(_ZAI, provider="zai", input_modalities=_TEXT_AND_IMAGE)
    local = _adapter(_LOCAL, provider="local")
    ollama = _adapter(_OLLAMA, provider="ollama")
    router = _routewise([zai, local, ollama])
    _open_circuit(router._health_registry, _ZAI)

    with pytest.raises(AllCircuitsOpenError) as raised:
        await router.chat_completion(_MODEL_ID, _MESSAGES, routing_options=_IMAGE)

    assert str(raised.value) == (
        f"No admissible route for model {_MODEL_ID}: {_ZAI}=circuit_open; "
        f"filtered out for input modalities ['image']: {_LOCAL}, {_OLLAMA}"
    )
    assert [adapter.calls for adapter in (zai, local, ollama)] == [0, 0, 0]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_routewise_no_route_for_the_modality_names_the_routes_it_filtered_out() -> None:
    router = _routewise([_adapter(_LOCAL, provider="local"), _adapter(_OLLAMA, provider="ollama")])

    with pytest.raises(UnsupportedInputModalityError) as raised:
        await router.chat_completion(_MODEL_ID, _MESSAGES, routing_options=_IMAGE)

    assert str(raised.value) == (
        f"No route for model {_MODEL_ID} accepts input modalities ['image']: "
        f"filtered out {_LOCAL}, {_OLLAMA}"
    )
    assert (raised.value.model_id, raised.value.modalities) == (_MODEL_ID, frozenset({"image"}))


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["chat", "stream"])
@pytest.mark.parametrize("muted_by", ["configured_weight", "admin_disabled"])
async def test_routewise_image_route_at_weight_0_is_the_requests_problem_not_an_outage(
    muted_by: str, stream: bool
) -> None:
    local = _adapter(_LOCAL, provider="local")
    zai = _adapter(_ZAI, provider="zai", input_modalities=_TEXT_AND_IMAGE)
    if muted_by == "admin_disabled":
        router = _routewise([local, zai], disabled=("zai",))
    else:
        router = _routewise([local, zai], weights=[1.0, 0.0])

    with pytest.raises(UnsupportedInputModalityError) as raised:
        if stream:
            async for _chunk in router.stream_chat_completion(
                _MODEL_ID, _MESSAGES, routing_options=_IMAGE
            ):
                pass
        else:
            await router.chat_completion(_MODEL_ID, _MESSAGES, routing_options=_IMAGE)

    # A weight-0 route is no RouteWise candidate, so only the text route is named.
    assert str(raised.value) == (
        f"No route for model {_MODEL_ID} accepts input modalities ['image']: filtered out {_LOCAL}"
    )
    assert (local.calls, zai.calls) == (0, 0)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_routewise_scoped_decision_keeps_the_refusal_its_caller_moves_on_from() -> None:
    router = _routewise([_adapter(_LOCAL, provider="local"), _adapter(_OLLAMA, provider="ollama")])
    options = RoutingRequestOptions(
        required_modalities=frozenset({"image"}), endpoint_scope=frozenset({_LOCAL})
    )

    with pytest.raises(AllCircuitsOpenError):
        await router.chat_completion(_MODEL_ID, _MESSAGES, routing_options=options)


@pytest.mark.unit
def test_routewise_empty_solve_names_media_no_enabled_route_takes() -> None:
    """The solve's own error says the same when no enabled route takes the media.

    ``_build_candidates`` raises it first; this is the answer when the route
    table changed between the build and the error, or anything else left the
    solve empty with only text routes refused.
    """
    router = _routewise([_adapter(_LOCAL, provider="local")])
    trace = RoutingTrace(modality_refused={_LOCAL})

    whole = router._no_decision_error(_MODEL_ID, trace, required_modalities=frozenset({"image"}))
    scoped = router._no_decision_error(
        _MODEL_ID,
        trace,
        required_modalities=frozenset({"image"}),
        endpoint_scope=frozenset({_LOCAL}),
    )

    assert isinstance(whole, UnsupportedInputModalityError)
    assert str(whole) == (
        f"No enabled route for model {_MODEL_ID} accepts input modalities ['image']: "
        f"no candidate reached admission; filtered out for input modalities ['image']: {_LOCAL}"
    )
    # A scoped solve keeps its disposition.
    assert type(scoped) is ValueError
