"""Endpoints, adapters and routers for the dispatch boundary's contracts: an adapter that
records its dispatches, a shared Fixed router, a RouteWise router and a policy that
names its own candidate order.

They lived in ``tests/unit/routing/test_dispatch_contract.py``, which other test modules
imported. Imported from a test module, the helpers loaded a second copy of it; from here
there is one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from routing.decisions import FallbackAttempt, RoutingDecision, RoutingTarget
from routing.endpoint_health import EndpointHealthRegistry
from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


_MODEL_ID = "compose-model"


_MESSAGES = [{"role": "user", "content": "hello"}]


_LOCAL_URL = "http://localhost:11434/v1"


_LOCAL_ENDPOINT = f"{_MODEL_ID}:local-11434"


_CLOUD_ENDPOINT = f"{_MODEL_ID}:zai-api"


_CHEAP_ENDPOINT = f"{_MODEL_ID}:cloud-b"


class _RecordingAdapter(BaseAdapter):
    """Adapter double that counts dispatches, can fail, and records parameters."""

    def __init__(
        self,
        config: ModelConfig,
        *,
        chat_error: BaseException | None = None,
        stream_error: BaseException | None = None,
    ) -> None:
        super().__init__(config)
        self.chat_error = chat_error
        self.stream_error = stream_error
        self.chat_calls = 0
        self.stream_calls = 0
        self.seen_params: list[dict[str, Any]] = []
        self.stream_closed = False

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        **params: Any,
    ) -> dict[str, Any]:
        self.chat_calls += 1
        self.seen_params.append(dict(params))
        if self.chat_error is not None:
            raise self.chat_error
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self,
        messages: list[dict[str, Any]],
        **params: Any,
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        self.stream_calls += 1
        self.seen_params.append(dict(params))
        try:
            if self.stream_error is not None:
                raise self.stream_error
            yield {"choices": [{"delta": {"content": "ok"}}]}
        finally:
            self.stream_closed = True


def _adapter(
    endpoint_id: str,
    *,
    provider: str,
    base_url: str,
    chat_error: BaseException | None = None,
    stream_error: BaseException | None = None,
) -> _RecordingAdapter:
    return _RecordingAdapter(
        ModelConfig(
            id=_MODEL_ID,
            name=_MODEL_ID,
            provider=provider,
            base_url=base_url,
            endpoint_id=endpoint_id,
            pricing={"prompt": "1", "completion": "1"},
            input_modalities=["text"],
        ),
        chat_error=chat_error,
        stream_error=stream_error,
    )


def _shared_router(*adapters: _RecordingAdapter) -> FixedRouter:
    router = FixedRouter(health_registry=EndpointHealthRegistry())
    router.register_route(_MODEL_ID, [(adapter, 1.0) for adapter in adapters])
    return router


def _routewise_router(table: FixedRouter) -> Any:
    from routing.routewise.config import RouteWiseConfig
    from routing.routewise.router import RouteWiseRouter

    return RouteWiseRouter(
        route_table=table,
        config=RouteWiseConfig(budget_alpha=0.0, random_seed=0, routewise_probe_enabled=False),
    )


class _PlannedPolicy:
    """Policy that names the candidate order itself, as ``FixedPolicy`` does."""

    def __init__(self, *, primary: str, primary_endpoint: str, fallback_endpoint: str) -> None:
        self._primary = primary
        self._primary_endpoint = primary_endpoint
        self._fallback_endpoint = fallback_endpoint

    def select_backend(self, *args: Any, **kwargs: Any) -> RoutingDecision:
        return RoutingDecision(
            backend=self._primary,
            target=RoutingTarget(endpoint_id=self._primary_endpoint),
        )

    def fallback_backends(self, *args: Any, **kwargs: Any) -> tuple[str, ...]:
        return ()

    def fallback_attempts(self, *args: Any, **kwargs: Any) -> tuple[FallbackAttempt, ...]:
        return (
            FallbackAttempt(
                backend="cloud",
                target=RoutingTarget(endpoint_id=self._fallback_endpoint),
            ),
        )
