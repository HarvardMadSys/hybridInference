"""Who may use the Playground: the ``playground_min_role`` runtime setting.

By default the ``internal`` role. Lowered to ``free``, every active account may
use it, held to what its API key would be: the models it may call, its quota and
its concurrency cap. Such an account learns nothing of the routes behind a model,
and the MCP proxy, which calls out from the gateway's own address, stays closed.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.config.runtime_settings import RuntimeSettings
from serving.servers.deps import AppServices, get_current_user
from serving.servers.routers import playground, playground_mcp, user_routes
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.utils.jwt import create_access_token
from tests.fixtures.experiments import RecordingLogStore
from tests.fixtures.playground import _Adapter, _chat, _client, _Deployment, _Store

pytestmark = pytest.mark.asyncio

SETTING = "playground_min_role"
PATHS = {
    "/internal/playground/chat": {"messages": [{"role": "user", "content": "hi"}]},
    "/internal/playground/responses": {"input": "hi", "stream": True},
    "/internal/playground/messages": {
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    },
}


def _user(role: str) -> dict[str, Any]:
    return {"user_id": f"u-{role}", "role": role, "is_admin": role == "admin"}


def _settings(stored: str | None) -> RuntimeSettings:
    """The runtime settings of a gateway whose database holds *stored*, or no row."""
    row = None if stored is None else {"key": SETTING, "value": stored, "value_type": "str"}
    return RuntimeSettings(AsyncMock(get_setting=AsyncMock(return_value=row)))


class _InternalDeployment(_Deployment):
    """``open-model`` for everyone, and ``internal-model`` for internal users."""

    def __init__(self) -> None:
        super().__init__()
        self.internal = _Adapter("internal-model", "lan", "http://10.0.0.6:8000/v1")
        self.router.register_route(
            "internal-model", [(self.internal, 1.0)], required_role="internal"
        )


@pytest.mark.parametrize(
    ("stored", "role", "let_in"),
    [
        # The highest role each value keeps out, and the lowest it lets in.
        (None, "free", False),
        (None, "pro", False),
        (None, "internal", True),
        (None, "admin", True),
        ("internal", "pro", False),
        ("internal", "internal", True),
        ("pro", "free", False),
        ("pro", "pro", True),
        ("free", "free", True),
        # Not a value the settings page or the API writes: read as the default,
        # which neither opens the Playground nor locks its users out.
        ("everyone", "pro", False),
        ("everyone", "internal", True),
    ],
)
async def test_the_setting_decides_which_roles_are_let_in(
    stored: str | None, role: str, let_in: bool
) -> None:
    deployment = _Deployment()
    async with _client(deployment, _user(role), runtime_settings=_settings(stored)) as client:
        listed = await client.get("/internal/playground/models")
        turns = [
            await client.post(path, json={"model": "open-model", **body})
            for path, body in PATHS.items()
        ]

    expected = 200 if let_in else 403
    assert [listed.status_code, *(turn.status_code for turn in turns)] == [expected] * 4
    assert deployment.calls == (3 if let_in else 0)


async def test_a_free_account_is_held_to_the_models_it_may_call() -> None:
    deployment = _InternalDeployment()
    async with _client(
        deployment, _user("free"), runtime_settings=_settings("free"), store=_Store()
    ) as client:
        listed = (await client.get("/internal/playground/models")).json()["models"]
        turns = [
            await client.post(path, json={"model": "internal-model", **body})
            for path, body in PATHS.items()
        ]
        unknown = await _chat(client, "no-such-model")

    assert [model["id"] for model in listed] == ["open-model"]
    # Answered as an unknown model is.
    assert [turn.status_code for turn in (*turns, unknown)] == [404] * 4
    assert deployment.internal.roles == []


async def test_a_free_account_is_held_to_its_quota_and_concurrency_cap() -> None:
    settings = _settings("free")
    deployment = _Deployment()
    spent = _Store(daily_quota=1.0, spent_today=2.0)
    async with _client(deployment, _user("free"), runtime_settings=settings, store=spent) as client:
        turns = [
            await client.post(path, json={"model": "open-model", **body})
            for path, body in PATHS.items()
        ]
    assert [turn.status_code for turn in turns] == [429] * 3
    assert deployment.calls == 0

    deployment.lan.gate = asyncio.Event()
    async with _client(deployment, _user("free"), limit=1, runtime_settings=settings) as client:
        first = asyncio.create_task(_chat(client, "open-model"))
        async with asyncio.timeout(10):
            while not deployment.lan.roles:
                await asyncio.sleep(0.01)
            second = await _chat(client, "open-model")
            deployment.lan.gate.set()
            assert (await first).status_code == 200
    assert second.status_code == 429
    # The key pool is told who asks, so keys kept for a higher role stay kept.
    assert deployment.lan.roles == ["free"]


async def test_a_free_account_learns_nothing_of_a_models_routes() -> None:
    deployment = _Deployment()
    async with _client(deployment, _user("free"), runtime_settings=_settings("free")) as client:
        (listed,) = (await client.get("/internal/playground/models")).json()["models"]
        turn = await _chat(client, "open-model")
        pinned = await _chat(client, "open-model", provider="staging")

    assert listed["providers"] == []
    assert turn.status_code == 200
    assert "ok" in turn.text
    for hidden in ("_playground_route", "_routing", "open-model:lan", "10.0.0.5"):
        assert hidden not in turn.text
    assert pinned.status_code == 403


async def test_a_free_accounts_trusted_headers_are_ignored() -> None:
    """A route pin is an administrator's, and the probe marker an internal user's."""
    deployment = _Deployment()
    log_store = RecordingLogStore()
    logger = CompletionsLogger(log_store=log_store)
    async with _client(
        deployment,
        _user("free"),
        runtime_settings=_settings("free"),
        log_store=log_store,
        completions_logger=logger,
    ) as client:
        response = await client.post(
            "/internal/playground/chat",
            json={"model": "open-model", **PATHS["/internal/playground/chat"]},
            headers={"X-Route-Pin": "staging", "X-Probe": "synthetic"},
        )
    await logger.stop()

    assert response.status_code == 200
    assert (len(deployment.lan.roles), deployment.staging.roles) == (1, [])
    (row,) = log_store.rows
    assert "synthetic_probe" not in row["metadata"]


async def test_a_stored_value_of_another_type_reads_as_the_default() -> None:
    row = {"key": SETTING, "value": "free", "value_type": "int"}
    settings = RuntimeSettings(AsyncMock(get_setting=AsyncMock(return_value=row)))
    assert await settings.get_choice(SETTING) == "internal"


async def test_the_mcp_proxy_stays_with_internal_users() -> None:
    app = FastAPI()
    app.include_router(playground_mcp.router)
    app.state.services = AppServices(router=None, runtime_settings=_settings("free"))
    app.dependency_overrides[get_current_user] = lambda: _user("free")
    server = {"url": "https://mcp.example/rpc", "connection_id": "conn-1"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        tools = await client.post("/internal/playground/mcp/tools", json=server)
        call = await client.post("/internal/playground/mcp/call", json={**server, "name": "t"})

    assert (tools.status_code, call.status_code) == (403, 403)


@pytest.mark.parametrize("path", PATHS)
async def test_a_turns_log_row_says_it_came_from_the_playground(path: str) -> None:
    log_store = RecordingLogStore()
    logger = CompletionsLogger(log_store=log_store)
    async with _client(
        _Deployment(),
        _user("free"),
        runtime_settings=_settings("free"),
        log_store=log_store,
        completions_logger=logger,
    ) as client:
        response = await client.post(path, json={"model": "open-model", **PATHS[path]})

    await logger.stop()

    assert response.status_code == 200
    (row,) = log_store.rows
    assert row["metadata"]["playground"] is True
    assert row["metadata"]["user_id"] == "u-free"


def _account_store(role: str, status: str = "active") -> AsyncMock:
    """An operational store that holds one account, with a live session."""
    store = AsyncMock()
    store.get_setting.return_value = None
    store.get_organization_membership.return_value = None
    store.get_user_avatar.return_value = None
    store.get_user_preferences.return_value = {}
    store.get_user_by_id.return_value = {
        "id": "u-1",
        "email": "a@example.edu",
        "user_name": "Ada",
        "password_hash": "hash",
        "role": role,
        "status": status,
        "email_verified": True,
        "created_at": datetime(2026, 6, 1, tzinfo=UTC),
        "last_login_at": None,
        "preferences": {},
    }
    return store


async def _as_account(store: AsyncMock, path: str, stored: str | None) -> Any:
    """GET *path* on the account's own console token, past the real session check."""
    app = FastAPI()
    app.include_router(playground.router)
    app.include_router(user_routes.router)
    app.state.services = AppServices(
        router=_Deployment().router, operational_store=store, runtime_settings=_settings(stored)
    )
    token = create_access_token(
        user_id="u-1", email="a@example.edu", session_id="s-1", is_admin=False, role="free"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path, headers={"Authorization": f"Bearer {token}"})


async def test_an_account_that_is_not_active_is_refused_whatever_the_setting(monkeypatch) -> None:
    monkeypatch.setattr("serving.servers.deps.require_live_session", AsyncMock())
    monkeypatch.setattr(
        "serving.servers.deps.organizations.suspended_organization_of",
        AsyncMock(return_value=None),
    )
    path = "/internal/playground/models"
    statuses = {
        status: (await _as_account(_account_store("free", status), path, "free")).status_code
        for status in ("active", "suspended", "pending")
    }
    assert statuses == {"active": 200, "suspended": 403, "pending": 403}


@pytest.mark.parametrize(
    ("role", "stored", "access"),
    [
        ("free", None, False),
        ("free", "free", True),
        ("free", "pro", False),
        ("pro", "pro", True),
        ("internal", None, True),
        ("admin", None, True),
    ],
)
async def test_the_console_is_told_whether_to_offer_the_playground(
    monkeypatch, role: str, stored: str | None, access: bool
) -> None:
    monkeypatch.setattr("serving.servers.deps.require_live_session", AsyncMock())
    monkeypatch.setattr(
        "serving.servers.deps.organizations.suspended_organization_of",
        AsyncMock(return_value=None),
    )
    me = await _as_account(_account_store(role), "/user/me", stored)

    assert me.status_code == 200, me.text
    assert me.json()["playground_access"] is access
