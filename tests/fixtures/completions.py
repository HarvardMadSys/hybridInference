"""Helpers the HTTP-surface tests share: a dummy adapter, its model config, a log
wait, and a streaming session for the completions stream.

They lived in ``tests/unit/serving/servers/routers/test_completions.py`` and
``test_completions_stream.py`` beside it, which other modules imported, an
integration one among them. Imported from a test module, the helpers loaded a
second copy of it; from here there is one.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from serving.adapters.base import BaseAdapter, ModelConfig
from serving.stream import done_sentinel, make_final_usage_chunk

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.servers.routers.completions_stream import (
    StreamSession,
)
from serving.servers.routers.routing_info import RoutingInfo


class DummyAdapter(BaseAdapter):
    stream_calls = 0

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        content = params.get("content", "Test response")
        resp = self.format_response(content=content, model=self.config.id)
        return resp

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        type(self).stream_calls += 1
        # Emit role and content chunks then final usage
        yield self.format_stream_chunk(model=self.config.id, content="Test ")
        yield self.format_stream_chunk(model=self.config.id, content="response")
        yield make_final_usage_chunk(
            model=self.config.id, messages=messages, total_content="Test response"
        )
        yield done_sentinel()


class VisibilityResolver:
    def __init__(self, overrides: dict[str, str]):
        self._overrides = overrides

    async def get_effective_required_role(self, model_id: str, default_role: str) -> str:
        return self._overrides.get(model_id, default_role)


def _mk_cfg(model_id: str) -> ModelConfig:
    return ModelConfig(
        id=model_id,
        name=model_id,
        provider="test",
        base_url="http://test",
        context_length=8192,
        max_output_length=4096,
        supported_params=["temperature", "top_p", "max_tokens"],
    )


async def _wait_for_db_log_kwargs(mock_log_store, timeout: float = 2.0) -> dict[str, Any] | None:
    """Wait for the background DB log task and return kwargs."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if mock_log_store.log_request.call_count > 0:
            return mock_log_store.log_request.call_args.kwargs
        await asyncio.sleep(0.05)
    return None


def _routing(model: str = "gpt-4") -> RoutingInfo:
    return RoutingInfo(request_id="rid-1", model=model)


DEEPSEEK_PRICING = {"prompt": "2", "completion": "8"}


def deepseek_pricing_lookup() -> PricingLookup:
    """A route registry with one priced deepseek adapter for ``deepseek-chat``."""
    config = SimpleNamespace(
        provider="deepseek",
        base_url="https://api.deepseek.example/v1",
        endpoint_id="deepseek-chat:deepseek-api",
        pricing=DEEPSEEK_PRICING,
    )
    route = SimpleNamespace(adapters=[(SimpleNamespace(config=config), 1.0)])
    return PricingLookup(router=SimpleNamespace(routes={"deepseek-chat": route}))


def _make_session(
    *,
    log_store: Any | None = None,
    cost_tracker: Any | None = None,
    completions_logger: Any | None = None,
    pricing_lookup: Any | None = None,
    is_synthetic_probe: bool = False,
    metadata: dict[str, Any] | None = None,
    routing: RoutingInfo | None = None,
    request_headers: Any | None = None,
    timeout_fired_probe: Any | None = None,
    start_time: float | None = None,
) -> StreamSession:
    routing = routing or _routing()
    if log_store is None:
        log_store = MagicMock()
        log_store.log_request = AsyncMock()
    if completions_logger is None:
        completions_logger = MagicMock(spec=CompletionsLogger)
    if cost_tracker is None:
        cost_tracker = MagicMock(spec=CostTracker)

        async def _identity_increment(**kwargs):
            return kwargs["routing"]

        cost_tracker.schedule_increment = AsyncMock(side_effect=_identity_increment)
        cost_tracker.charge = MagicMock(side_effect=lambda **kwargs: kwargs["routing"])
    if pricing_lookup is None:
        pricing_lookup = MagicMock(spec=PricingLookup)
        pricing_lookup.raw_dict_for_routing = MagicMock(return_value=None)

    return StreamSession(
        routing=routing,
        model=routing.model,
        messages=[{"role": "user", "content": "hi"}],
        params={"stream": True},
        request_id="rid-1",
        start_time=start_time if start_time is not None else time.time(),
        request_headers=request_headers or {},
        metadata=metadata if metadata is not None else {},
        user_id="user-1",
        is_synthetic_probe=is_synthetic_probe,
        # Mirror the historical behavior: a synthetic probe suppresses logging.
        suppress_synthetic_logging=is_synthetic_probe,
        log_store=log_store,
        active_router=MagicMock(),
        cost_tracker=cost_tracker,
        completions_logger=completions_logger,
        pricing_lookup=pricing_lookup,
        get_adapter_config_for_provider=lambda _provider, _base_url: None,
        timeout_fired_probe=timeout_fired_probe,
    )
