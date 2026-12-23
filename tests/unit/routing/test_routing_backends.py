"""Behavioral contracts for the local and RouteWise cloud backends."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from routing.backends import CloudBackend, LocalBackend, RouteWiseCloudBackend, RoutingBackend
from routing.protocols import RoutingRequestOptions
from routing.routers import FixedRouter, RoutingObservation
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from serving.adapters.base import BaseAdapter, ModelConfig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_MODEL_ID = "hybrid-model"
_MESSAGES = [{"role": "user", "content": "hello"}]
_LOCAL_ENDPOINT = f"{_MODEL_ID}:local-12003"
_CLOUD_ENDPOINT = f"{_MODEL_ID}:zai-api"
_CLOUD_ENDPOINT_2 = f"{_MODEL_ID}:openrouter-api"


class _BackendAdapter(BaseAdapter):
    """Adapter double that records calls and can fail on demand."""

    def __init__(
        self,
        config: ModelConfig,
        *,
        chat_error: BaseException | None = None,
        stream_chunks: tuple[str, ...] = (),
        stream_error: BaseException | None = None,
    ) -> None:
        super().__init__(config)
        self.chat_error = chat_error
        self.stream_chunks = stream_chunks
        self.stream_error = stream_error
        self.chat_calls = 0
        self.stream_calls = 0
        self.chat_params: list[dict[str, Any]] = []

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        **params: Any,
    ) -> dict[str, Any]:
        self.chat_calls += 1
        self.chat_params.append(dict(params))
        if self.chat_error is not None:
            raise self.chat_error
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self,
        messages: list[dict[str, Any]],
        **params: Any,
    ) -> AsyncGenerator[str, None]:
        self.stream_calls += 1
        for chunk in self.stream_chunks:
            yield chunk
        if self.stream_error is not None:
            raise self.stream_error


def _adapter(
    endpoint_id: str,
    *,
    provider: str | None = None,
    price: str = "1",
    chat_error: BaseException | None = None,
    stream_chunks: tuple[str, ...] = (),
) -> _BackendAdapter:
    config = ModelConfig(
        id=_MODEL_ID,
        name=_MODEL_ID,
        provider=provider or endpoint_id,
        base_url=f"https://{endpoint_id}.example/v1",
        endpoint_id=endpoint_id,
        pricing={"prompt": price, "completion": price},
        input_modalities=["text"],
    )
    return _BackendAdapter(config, chat_error=chat_error, stream_chunks=stream_chunks)


def _route_table(*adapters: _BackendAdapter) -> FixedRouter:
    table = FixedRouter()
    table.register_route(_MODEL_ID, [(adapter, 1.0) for adapter in adapters])
    return table


def _cloud_backend(
    table: FixedRouter,
    *,
    endpoint_scope: frozenset[str] = frozenset({_CLOUD_ENDPOINT, _CLOUD_ENDPOINT_2}),
) -> RouteWiseCloudBackend:
    router = RouteWiseRouter(
        config=RouteWiseConfig(
            budget_alpha=0.0,
            fallback_mode="policy",
            random_seed=0,
        ),
    )
    return RouteWiseCloudBackend(
        router,
        table=table,
        endpoint_scope=endpoint_scope,
        model_scope={_MODEL_ID},
    )


def _observation(endpoint_id: str, *, success: bool = True) -> RoutingObservation:
    return RoutingObservation(
        model_id=_MODEL_ID,
        endpoint_id=endpoint_id,
        ttft_ms=12.0,
        total_latency_ms=40.0,
        token_count=8,
        success=success,
    )


@pytest.mark.unit
def test_local_backend_rejects_a_router_missing_the_request_contract() -> None:
    with pytest.raises(TypeError, match="chat_completion"):
        LocalBackend(object())  # type: ignore[arg-type]


@pytest.mark.unit
def test_local_backend_without_a_scope_claims_every_endpoint() -> None:
    # An undeclared scope is the single-domain default; the hybrid router keeps
    # its dispatch record for the ambiguous case.
    backend = LocalBackend(_route_table(_adapter(_LOCAL_ENDPOINT, provider="local")))

    assert backend.endpoint_scope is None
    assert backend.owns_observation(_observation(_CLOUD_ENDPOINT))


@pytest.mark.unit
def test_a_scoped_local_backend_without_a_route_table_grants_nothing() -> None:
    """An error here would be read as "no restriction" by the hybrid layer."""
    backend = LocalBackend(RouteWiseRouter(), endpoint_scope={_LOCAL_ENDPOINT})

    assert backend.dispatch_scope(_MODEL_ID) == frozenset()
    assert backend.scope_endpoints({_LOCAL_ENDPOINT}, _MODEL_ID) == frozenset()


@pytest.mark.unit
def test_cloud_backend_role_cannot_be_implemented_without_ownership() -> None:
    """An incomplete cloud backend must fail at construction, not at feedback.

    ``owns_observation`` is the one thing the role cannot delegate: without it
    the hybrid router only notices on the feedback path, and only once a
    dispatch record is gone -- where the missing attribution silently costs a
    learning sample.
    """

    class IncompleteCloudBackend(CloudBackend):
        pass

    with pytest.raises(TypeError, match="abstract method"):
        IncompleteCloudBackend(FixedRouter())


@pytest.mark.unit
@pytest.mark.asyncio
async def test_scoped_local_dispatch_does_not_fall_back_into_the_cloud() -> None:
    """A domain's fallback candidates must stay inside its own domain.

    ``preferred_endpoint_id`` only aims the first attempt. If that attempt
    fails, the wrapped router walks the rest of the route, and on the shared
    production router those remaining candidates include the cloud endpoints --
    so the dispatch scope, not the preference, is what bounds the domain.
    """

    local = _adapter(_LOCAL_ENDPOINT, provider="local", chat_error=ConnectionError("local down"))
    cloud = _adapter(_CLOUD_ENDPOINT, provider="zai")
    router = FixedRouter()
    router.register_route(_MODEL_ID, [(local, 1.0), (cloud, 1.0)])

    # The local attempt's own error surfaces: the cloud candidate was never
    # tried, so it could not become a fallback.
    with pytest.raises(ConnectionError, match="local down"):
        await router.chat_completion(
            _MODEL_ID,
            _MESSAGES,
            routing_options=RoutingRequestOptions(endpoint_scope=frozenset({_LOCAL_ENDPOINT})),
        )

    assert local.chat_calls == 1
    assert cloud.chat_calls == 0


@pytest.mark.unit
def test_cloud_backend_requires_an_explicit_endpoint_scope() -> None:
    table = _route_table(_adapter(_CLOUD_ENDPOINT))

    with pytest.raises(ValueError, match="non-empty endpoint_scope"):
        RouteWiseCloudBackend(
            RouteWiseRouter(config=RouteWiseConfig()), table=table, endpoint_scope=set()
        )


@pytest.mark.unit
def test_cloud_backend_view_exposes_only_the_declared_cloud_candidates() -> None:
    local = _adapter(_LOCAL_ENDPOINT, provider="local")
    cloud = _adapter(_CLOUD_ENDPOINT, provider="zai")
    backend = _cloud_backend(_route_table(local, cloud))

    assert isinstance(backend, RoutingBackend)
    assert backend.name == "cloud"
    assert backend.endpoint_scope == frozenset({_CLOUD_ENDPOINT, _CLOUD_ENDPOINT_2})
    assert backend.allowed_endpoints() == frozenset({_CLOUD_ENDPOINT})
    assert [route.canonical_model_id for route in backend.view.iter_effective_routes()] == [
        _MODEL_ID
    ]
    assert [adapter for adapter, _ in backend.view.iter_effective_routes()[0].adapters] == [cloud]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cloud_backend_never_dispatches_a_local_candidate() -> None:
    local = _adapter(_LOCAL_ENDPOINT, provider="local")
    cloud = _adapter(_CLOUD_ENDPOINT, provider="zai", stream_chunks=("data: [DONE]\n\n",))
    backend = _cloud_backend(_route_table(local, cloud))

    response = await backend.chat_completion(_MODEL_ID, _MESSAGES, request_id="cloud-only")

    assert response["_routing"]["endpoint_id"] == _CLOUD_ENDPOINT
    assert cloud.chat_calls == 1
    assert local.chat_calls == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cloud_backend_excludes_local_endpoints_from_background_probes() -> None:
    local = _adapter(_LOCAL_ENDPOINT, provider="local")
    cloud = _adapter(_CLOUD_ENDPOINT, provider="zai")
    backend = _cloud_backend(_route_table(local, cloud))

    results = await backend.router.run_probe_once(idle_only=False)

    assert [result.endpoint_id for result in results] == [_CLOUD_ENDPOINT]
    assert local.chat_calls == 0


@pytest.mark.unit
def test_cloud_backend_refresh_rebuilds_the_projection() -> None:
    first = _adapter(_CLOUD_ENDPOINT, provider="zai")
    table = _route_table(first)
    backend = _cloud_backend(table, endpoint_scope=frozenset({_CLOUD_ENDPOINT, _CLOUD_ENDPOINT_2}))
    original_view = backend.view

    second = _adapter(_CLOUD_ENDPOINT_2, provider="openrouter")
    table.register_route(_MODEL_ID, [(first, 1.0), (second, 1.0)])
    backend.refresh_route_table()

    # The view stays the same object so the wrapped router keeps reading the
    # source table through it; only its projection cache is dropped.
    assert backend.view is original_view
    assert backend.allowed_endpoints() == frozenset({_CLOUD_ENDPOINT, _CLOUD_ENDPOINT_2})


@pytest.mark.unit
def test_cloud_backend_refresh_preserves_router_diagnostic_state() -> None:
    cloud = _adapter(_CLOUD_ENDPOINT, provider="zai")
    backend = _cloud_backend(_route_table(cloud), endpoint_scope=frozenset({_CLOUD_ENDPOINT}))
    backend.router._last_lp_statuses[_MODEL_ID] = "optimal"
    backend.router._last_lp_weights[_MODEL_ID] = {_CLOUD_ENDPOINT: 1.0}

    backend.router.refresh_route_table()
    assert backend.router._last_lp_statuses[_MODEL_ID] == "optimal"

    backend.refresh_route_table()

    # Re-binding through attach_route_table would clear diagnostic LP snapshots
    # instead of taking the in-place refresh path.
    assert backend.router._last_lp_statuses[_MODEL_ID] == "optimal"
    assert backend.router._last_lp_weights[_MODEL_ID] == {_CLOUD_ENDPOINT: 1.0}


@pytest.mark.unit
async def test_invalid_cloud_edit_raises_and_preserves_previous_routes(caplog) -> None:
    cloud = _adapter(_CLOUD_ENDPOINT)
    table = _route_table(cloud)
    backend = _cloud_backend(table)
    router = backend.router
    router._last_lp_statuses[_MODEL_ID] = "optimal"

    cloud.config.provider_type = "quota"
    with pytest.raises(ValueError, match="quota"):
        backend.refresh_route_table()

    assert "Invalid RouteWise cloud routes" in caplog.text
    assert backend.dispatch_scope(_MODEL_ID) == {_CLOUD_ENDPOINT}
    assert _CLOUD_ENDPOINT in {c.endpoint_id for c in router.route_candidates[_MODEL_ID]}
    assert router._last_lp_statuses[_MODEL_ID] == "optimal"

    cloud.config.provider_type = "on_demand"
    backend.refresh_route_table()
    assert backend.dispatch_scope(_MODEL_ID) == {_CLOUD_ENDPOINT}
    response = await backend.chat_completion(_MODEL_ID, _MESSAGES)
    assert response["_routing"]["endpoint_id"] == _CLOUD_ENDPOINT


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cloud_backend_does_not_stop_a_router_started_by_another_owner() -> None:
    cloud = _adapter(_CLOUD_ENDPOINT, provider="zai")
    router = RouteWiseRouter(
        config=RouteWiseConfig(
            budget_alpha=0.0,
            random_seed=0,
            routewise_probe_enabled=True,
            routewise_probe_interval_sec=3600,
        ),
    )
    backend = RouteWiseCloudBackend(
        router,
        table=_route_table(cloud),
        endpoint_scope={_CLOUD_ENDPOINT},
        model_scope={_MODEL_ID},
        manage_lifecycle=True,
    )
    await router.start()  # The composition root owns this lifecycle.
    original_probe = router._probe_task
    assert original_probe is not None and not original_probe.done()
    try:
        assert await backend.start() is False
        assert await backend.stop() is False
        assert router._probe_task is original_probe
        assert not original_probe.done()
    finally:
        await router.stop()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_backend_lifecycle_is_opt_in() -> None:
    cloud = _adapter(_CLOUD_ENDPOINT, provider="zai")
    backend = _cloud_backend(_route_table(cloud), endpoint_scope=frozenset({_CLOUD_ENDPOINT}))

    assert backend.manages_lifecycle is False
    assert await backend.start() is False
    assert await backend.stop() is False


# --- policy targets that name a provider ---------------------------------------------


@pytest.mark.unit
def test_a_provider_target_resolves_only_inside_the_cloud_range(monkeypatch) -> None:
    """A provider target goes through the router's own resolution, then the range check.

    The RouteWise router resolves a provider from its candidates; whatever it
    returns, the backend must still refuse an endpoint outside the cloud range,
    so a local endpoint can never be accepted as a cloud target.
    """
    from routing.decisions import RoutingTarget

    local = _adapter(_LOCAL_ENDPOINT, provider="ollama")
    cloud = _adapter(_CLOUD_ENDPOINT, provider="zai")
    backend = _cloud_backend(
        _route_table(local, cloud), endpoint_scope=frozenset({_CLOUD_ENDPOINT})
    )
    answers = {"zai": _CLOUD_ENDPOINT, "ollama": _LOCAL_ENDPOINT, "nobody": None}
    monkeypatch.setattr(
        backend._router,
        "preferred_endpoint_for_provider",
        lambda model_id, provider: answers[provider],
    )

    assert backend.resolve_target(RoutingTarget(provider="zai"), _MODEL_ID) == _CLOUD_ENDPOINT
    assert backend.resolve_target(RoutingTarget(provider="ollama"), _MODEL_ID) is None
    assert backend.resolve_target(RoutingTarget(provider="nobody"), _MODEL_ID) is None
    assert backend.resolve_target(RoutingTarget(endpoint_id=_LOCAL_ENDPOINT), _MODEL_ID) is None
    assert backend.resolve_target(RoutingTarget(endpoint_id=_CLOUD_ENDPOINT), "other-model") is None
