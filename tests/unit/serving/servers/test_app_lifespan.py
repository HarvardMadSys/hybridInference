"""What the gateway finishes before it accepts its first request."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
from fastapi import APIRouter
from fastapi.routing import _IncludedRouter

import serving.servers.app as app_module


async def test_the_first_request_compiles_no_route(monkeypatch) -> None:
    app = app_module.create_app()
    compiled = []
    compile_route = _IncludedRouter._build_effective_context

    def counting(self, route):
        compiled.append(route)
        return compile_route(self, route)

    monkeypatch.setattr(_IncludedRouter, "_build_effective_context", counting)

    outer, inner = APIRouter(), APIRouter()

    @inner.get("/added-during-startup")
    async def added() -> dict[str, bool]:
        return {"ok": True}

    outer.include_router(inner, prefix="/nested")

    compiled_before_bootstrap = 0

    async def initialize():
        nonlocal compiled_before_bootstrap
        compiled_before_bootstrap = len(compiled)
        app.include_router(outer)
        return MagicMock()

    monkeypatch.setattr(app_module.bootstrap, "initialize", initialize)
    monkeypatch.setattr(app_module.bootstrap, "start_batch_scheduler", MagicMock())
    monkeypatch.setattr(app_module.bootstrap, "shutdown", AsyncMock())

    async with app_module.lifespan(app):
        # Bootstrap starts probes that time upstreams on this event loop.
        assert compiled_before_bootstrap > 100
        assert added in {getattr(route, "endpoint", None) for route in compiled}
        compiled.clear()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/nested/added-during-startup")).status_code == 200
            assert (await client.get("/no-such-path")).status_code == 404

    assert compiled == []
