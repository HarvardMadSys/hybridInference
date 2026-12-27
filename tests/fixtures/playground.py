"""The playground over an in-memory deployment and store: an adapter that streams one token
and records the caller's role, an internal user's client, and a chat request.

They lived in ``tests/unit/serving/servers/routers/test_playground_access.py``, which
other test modules imported. Imported from a test module, the helpers loaded a second
copy of it; from here there is one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.servers.concurrency import (
    UserConcurrencyLimiter,
    static_limits_provider,
)
from serving.servers.deps import AppServices, get_current_user
from serving.servers.routers import playground
from serving.stream import done_sentinel
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    import asyncio
    from collections.abc import AsyncGenerator


INTERNAL = {"user_id": "u-internal", "role": "internal", "is_admin": False}


class _Adapter(BaseAdapter):
    """Streams one token; records the caller role the key pool would read."""

    def __init__(self, model_id: str, provider: str, base_url: str) -> None:
        super().__init__(
            ModelConfig(
                id=model_id,
                name=model_id,
                provider=provider,
                base_url=base_url,
                endpoint_id=f"{model_id}:{provider}",
            )
        )
        self.roles: list[Any] = []
        self.params: list[dict[str, Any]] = []
        self.gate: asyncio.Event | None = None
        self.usage: dict[str, Any] | None = None

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        self.roles.append(req_ctx.get().get(req_ctx.USER_ROLE))
        self.params.append(dict(params))
        if self.gate is not None:
            await self.gate.wait()
        yield self.format_stream_chunk(model=self.config.id, content="ok")
        if self.usage is not None:
            yield {"choices": [], "usage": self.usage}
        yield done_sentinel()


class _Deployment:
    def __init__(self) -> None:
        self.lan = _Adapter("open-model", "lan", "http://10.0.0.5:8000/v1")
        self.staging = _Adapter("open-model", "staging", "https://staging.example/v1")
        self.private = _Adapter("admin-model", "private", "https://private.example/v1")
        self.router = FixedRouter()
        self.router.register_route("open-model", [(self.lan, 1.0), (self.staging, 0.0001)])
        self.router.register_route("admin-model", [(self.private, 1.0)], required_role="admin")
        self.router._select_adapter = self._first  # type: ignore[assignment]

    def _first(self, model_id: str, *, pin_provider: str | None = None, **_: Any) -> Any:
        route = self.router.routes[model_id]
        for adapter, _weight in route.adapters:
            if pin_provider in (None, adapter.config.provider):
                return adapter
        return None

    @property
    def calls(self) -> int:
        return len(self.lan.roles) + len(self.staging.roles) + len(self.private.roles)


class _Store:
    """The store surface the playground's quota gate and spend ledger use.

    The account holds a live key carrying ``daily_quota``, unless ``live_key`` is
    False: then no key answers for it, and the quota it records,
    ``account_quota`` (None: it records no quota and holds no key rows), holds it.
    """

    def __init__(
        self,
        *,
        daily_quota: float = 100.0,
        spent_today: float = 0.0,
        live_key: bool = True,
        account_quota: dict[str, Any] | None = None,
    ) -> None:
        self.daily_quota = daily_quota
        self.spent_today = spent_today
        self.live_key = live_key
        self.account_quota = account_quota
        self.increments: list[dict[str, Any]] = []

    async def get_quota_context_for_user(self, user_id: str) -> list[dict[str, Any]]:
        if not self.live_key:
            return []
        return [{"quota_daily_cost_usd": self.daily_quota, "quota_monthly_cost_usd": None}]

    async def get_account_quota(self, user_id: str) -> dict[str, Any] | None:
        return self.account_quota

    async def get_user_preferences(self, user_id: str) -> dict[str, Any]:
        """The playground reads the models that are off for the account; none here."""
        return {}

    async def get_user_cost_today(self, user_id: str) -> float:
        return self.spent_today

    async def increment_user_cost(
        self,
        user_id: str,
        cost: float,
        *,
        day: str,
        api_key_id: int | None = None,
        requests: int = 1,
        **_: Any,
    ) -> None:
        self.increments.append(
            {"user_id": user_id, "cost": cost, "api_key_id": api_key_id, "day": day}
        )


def _client(
    deployment: _Deployment,
    user: dict[str, Any],
    limit: int = 8,
    store: Any = None,
    limiter: UserConcurrencyLimiter | None = None,
    concurrency_resolver: Any = None,
    runtime_settings: Any = None,
    log_store: Any = None,
    completions_logger: Any = None,
) -> AsyncClient:
    app = FastAPI()
    app.include_router(playground.router)
    limits = {"free": limit, "pro": limit, "internal": limit, "admin": limit}
    app.state.services = AppServices(
        router=deployment.router,
        user_concurrency_limiter=limiter or UserConcurrencyLimiter(static_limits_provider(limits)),
        operational_store=store,
        model_concurrency_resolver=concurrency_resolver,
        runtime_settings=runtime_settings,
        log_store=log_store,
        completions_logger=completions_logger,
    )
    app.dependency_overrides[get_current_user] = lambda: user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _chat(client: AsyncClient, model: str, **extra: Any) -> Any:
    body = {"model": model, "messages": [{"role": "user", "content": "hi"}], **extra}
    return await client.post("/internal/playground/chat", json=body)
