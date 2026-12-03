"""A gateway that serves auto models through the real handlers, and its recorders.

They lived in ``tests/unit/serving/servers/test_auto_mode_surfaces.py``, which
other test modules imported. Imported from a test module, the helpers loaded a
second copy of it; from here there is one.
"""

from __future__ import annotations

import asyncio
import copy
import time
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import serving.config.runtime_settings as runtime_settings_module
import serving.servers.concurrency as concurrency_module
from routing.model_selection import parse_auto_config
from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.auto_mode import AUTO_MODE_SETTING_KEY, AutoMode
from serving.batch.interactive_load import InteractiveLoad
from serving.config.runtime_settings import RuntimeSettings
from serving.servers.auth import optional_verify_api_key, verify_api_key
from serving.servers.concurrency import UserConcurrencyLimiter, static_limits_provider
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import anthropic_messages, compat, completions, models, responses
from tests.fixtures.completions import VisibilityResolver

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


FRONTIER = "frontier-a"


MID = "mid-b"


SMALL = "small-c"


AUTO_SECTION = {
    "default_profile": "balance",
    "profiles": {
        "intelligence": {
            "candidates": [
                {"model": FRONTIER, "reasoning_effort": "high"},
                {"model": MID, "reasoning_effort": "high"},
            ]
        },
        "balance": {"candidates": [{"model": MID}, {"model": FRONTIER}]},
        "fast": {"candidates": [{"model": SMALL}, {"model": MID, "reasoning_effort": "low"}]},
    },
}


USER = {"user_id": "user-1", "role": "free", "authenticated": True, "is_admin": False}


class _Recorder(BaseAdapter):
    """Answers as its own model and records what it was sent."""

    def __init__(self, config: ModelConfig, served: list[str]) -> None:
        super().__init__(config)
        self.calls: list[dict[str, Any]] = []
        self._served = served

    def _record(self, messages: list[dict[str, Any]], params: dict[str, Any]) -> None:
        self.calls.append({"messages": messages, "params": params})
        self._served.append(self.config.id)

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        self._record(messages, params)
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        self._record(messages, params)
        yield self.format_stream_chunk(model=self.config.id, content="ok")
        yield self.format_stream_chunk(model=self.config.id, content="", finish_reason="stop")
        yield "data: [DONE]\n\n"


class _NativeRecorder(_Recorder):
    """An Anthropic-native endpoint: forwarded the body as it is."""

    native_format = "anthropic"

    async def messages(
        self, body, *, request_id, usage_sink=None, extra_headers=None
    ) -> dict[str, Any]:
        self._record(copy.deepcopy(body["messages"]), {})
        return {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": self.config.id,
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }


def _cfg(model_id: str, **overrides) -> ModelConfig:
    return ModelConfig(
        **{
            "id": model_id,
            "name": model_id,
            "provider": f"provider-{model_id}",
            "base_url": "http://test",
            "supports_tools": True,
            "supported_params": ["temperature", "max_tokens", "reasoning_effort"],
            "reasoning_efforts": ["low", "high"],
            **overrides,
        }
    )


class _Disabled:
    """The admin provider kill switch, as the router reads it."""

    def __init__(self) -> None:
        self.providers: set[str] = set()

    def is_disabled(self, provider: str) -> bool:
        return provider in self.providers


class _SettingsStore:
    def __init__(self, values: dict[str, bool]) -> None:
        self.values = values

    async def get_setting(self, key: str) -> dict[str, str] | None:
        if key not in self.values:
            return None
        return {"value": str(self.values[key]), "value_type": "bool"}


class _Gateway:
    """The app, its candidates' adapters, and the controls a test turns."""

    def __init__(
        self,
        mock_db_logger,
        mock_log_store,
        *,
        user: dict[str, Any] = USER,
        native_frontier: bool = False,
    ):
        self._served: list[str] = []
        frontier_type = _NativeRecorder if native_frontier else _Recorder
        self.adapters = {
            FRONTIER: frontier_type(
                _cfg(
                    FRONTIER,
                    context_length=200_000,
                    max_output_length=32_000,
                    input_modalities=["text", "image"],
                ),
                self._served,
            ),
            MID: _Recorder(_cfg(MID, context_length=32_000, max_output_length=8_000), self._served),
            SMALL: _Recorder(
                _cfg(
                    SMALL,
                    context_length=16_000,
                    max_output_length=4_000,
                    supports_tools=False,
                    supported_params=["temperature", "max_tokens"],
                    reasoning_efforts=[],
                ),
                self._served,
            ),
        }
        self.router = FixedRouter()
        for model_id, adapter in self.adapters.items():
            self.router.register_route(model_id, [(adapter, 1.0)])
        self.disabled = _Disabled()
        self.router.disabled_provider_resolver = self.disabled
        self.visibility = VisibilityResolver({})
        self.log_store = mock_log_store
        self.app = FastAPI()
        self.app.state.services = AppServices(
            router=self.router,
            db_logger=mock_db_logger,
            log_store=mock_log_store,
            model_visibility_resolver=self.visibility,
            auto_mode=AutoMode(parse_auto_config(AUTO_SECTION)),
        )
        install_error_handlers(self.app)
        self.app.dependency_overrides[verify_api_key] = lambda: user
        self.app.dependency_overrides[optional_verify_api_key] = lambda: user
        for module in (completions, compat, anthropic_messages, models, responses):
            self.app.include_router(module.router)
        self.switch(on=True)

    def switch(self, *, on: bool) -> None:
        runtime_settings_module._runtime_settings = RuntimeSettings(
            _SettingsStore({AUTO_MODE_SETTING_KEY: on})
        )

    def down(self, *model_ids: str) -> None:
        self.disabled.providers = {f"provider-{model_id}" for model_id in model_ids}

    def served(self) -> list[str]:
        """Return which candidate served each call so far, in order."""
        return list(self._served)

    def last_call(self, model_id: str) -> dict[str, Any]:
        return self.adapters[model_id].calls[-1]

    async def post(self, path: str, body: dict[str, Any], headers: dict[str, str] | None = None):
        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(path, json=body, headers=headers or {})

    async def get(self, path: str, headers: dict[str, str] | None = None):
        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path, headers=headers or {})

    async def logged(self, timeout: float = 2.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.log_store.log_request.call_count > 0:
                return self.log_store.log_request.call_args.kwargs
            await asyncio.sleep(0.02)
        raise AssertionError("no request was logged")

    async def sessions(self, count: int, timeout: float = 2.0) -> list[tuple[str, str]]:
        """Return ``(session action, model logged)`` for the first ``count`` messages requests.

        The log is written in the background; /v1/messages request ids order by
        arrival, so the rows are put back in the order the requests were sent.
        """
        deadline = time.time() + timeout
        while self.log_store.log_request.call_count < count:
            if time.time() > deadline:
                raise AssertionError(f"{self.log_store.log_request.call_count} of {count} logged")
            await asyncio.sleep(0.02)
        rows = sorted(
            (call.kwargs for call in self.log_store.log_request.call_args_list),
            key=lambda row: row["request_id"],
        )
        return [(row["metadata"]["auto"]["session_action"], row["model_id"]) for row in rows]


def _capture_interactive_load(gateway: _Gateway, monkeypatch) -> InteractiveLoad:
    load = InteractiveLoad()
    monkeypatch.setattr(concurrency_module, "INTERACTIVE_LOAD", load)
    gateway.app.state.services.user_concurrency_limiter = UserConcurrencyLimiter(
        static_limits_provider({"free": 10, "pro": 10, "internal": 10, "admin": 10})
    )
    return load


def _chat(model: str, messages: list[dict[str, Any]] | None = None, **extra) -> dict[str, Any]:
    return {"model": model, "messages": messages or [{"role": "user", "content": "hi"}], **extra}


def _anthropic(model: str, messages: list[dict[str, Any]] | None = None, **extra):
    return {
        "model": model,
        "max_tokens": 1024,
        "messages": messages or [{"role": "user", "content": "hi"}],
        **extra,
    }
