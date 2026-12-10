"""Tests for the request timeout middleware."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from serving.servers.middleware.timeout import (
    _DEFAULT_STREAM_TIMEOUT_S,
    _DEFAULT_TIMEOUT_S,
    TimeoutMiddleware,
    _parse_stream_timeout_env,
    _parse_timeout_env,
)
from serving.servers.streaming_state import REQUEST_TIMEOUT_SCOPE_STATE_KEY


def _build_app(timeout_s: float) -> FastAPI:
    app = FastAPI()
    app.add_middleware(TimeoutMiddleware, timeout_s=timeout_s)

    @app.get("/fast")
    async def fast() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/slow")
    async def slow() -> dict[str, str]:
        await asyncio.sleep(1.0)
        return {"ok": "yes"}

    return app


@pytest.mark.asyncio
async def test_fast_request_passes_through() -> None:
    app = _build_app(timeout_s=1.0)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/fast")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_slow_request_returns_504() -> None:
    app = _build_app(timeout_s=0.05)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/slow")
    assert response.status_code == 504
    assert "Gateway Timeout" in response.text


@pytest.mark.asyncio
async def test_timeout_scope_exposed_in_scope_state() -> None:
    """Handlers can read the middleware's cancel scope to classify aborts.

    ``cancel_called`` must be False while the request is healthy and flip to
    True once the deadline fires — that is the signal StreamSession uses to
    log 504 (gateway timeout) instead of 499 (client disconnect).
    """
    captured: list = []
    app = FastAPI()
    app.add_middleware(TimeoutMiddleware, timeout_s=0.05)

    @app.get("/probe")
    async def probe(request: Request) -> dict[str, bool]:
        timeout_scope = request.scope["state"][REQUEST_TIMEOUT_SCOPE_STATE_KEY]
        return {"fired": timeout_scope.cancel_called}

    @app.get("/slow-capture")
    async def slow_capture(request: Request) -> dict[str, str]:
        captured.append(request.scope["state"][REQUEST_TIMEOUT_SCOPE_STATE_KEY])
        await asyncio.sleep(1.0)
        return {"ok": "yes"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/probe")
        assert response.json() == {"fired": False}

        response = await client.get("/slow-capture")
        assert response.status_code == 504

    assert len(captured) == 1
    assert captured[0].cancel_called is True


def _set_env(monkeypatch: pytest.MonkeyPatch, name: str, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(None, _DEFAULT_TIMEOUT_S, id="unset-uses-default"),
        pytest.param("  ", _DEFAULT_TIMEOUT_S, id="empty-uses-default"),
        pytest.param("not-a-number", _DEFAULT_TIMEOUT_S, id="non-numeric-uses-default"),
        pytest.param("0", _DEFAULT_TIMEOUT_S, id="zero-uses-default"),
        pytest.param("-5", _DEFAULT_TIMEOUT_S, id="negative-uses-default"),
        pytest.param("30.5", 30.5, id="valid-value"),
    ],
)
def test_parse_timeout_env(monkeypatch: pytest.MonkeyPatch, value, expected) -> None:
    _set_env(monkeypatch, "REQUEST_TIMEOUT_SECONDS", value)
    assert _parse_timeout_env() == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(None, _DEFAULT_STREAM_TIMEOUT_S, id="unset-uses-default"),
        pytest.param("  ", _DEFAULT_STREAM_TIMEOUT_S, id="empty-uses-default"),
        pytest.param("not-a-number", _DEFAULT_STREAM_TIMEOUT_S, id="non-numeric-uses-default"),
        # Non-positive values intentionally disable the stream cap.
        pytest.param("0", None, id="zero-disables-cap"),
        pytest.param("-5", None, id="negative-disables-cap"),
        pytest.param("3600.5", 3600.5, id="valid-value"),
    ],
)
def test_parse_stream_timeout_env(monkeypatch: pytest.MonkeyPatch, value, expected) -> None:
    _set_env(monkeypatch, "STREAM_REQUEST_TIMEOUT_SECONDS", value)
    assert _parse_stream_timeout_env() == expected
