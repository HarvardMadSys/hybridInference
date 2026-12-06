"""Usage Insights through an external agent: the engine setting, the agents, their test."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.admin import usage_insights_engine as engines
from serving.servers.deps import AppServices, get_admin_audit_actor, verify_admin_access
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import usage_insights as ui
from tests.fixtures.audit import ADMIN_ACTOR

AGENTS = {
    "configured": True,
    "agents": [
        {
            "id": "agy",
            "label": "Antigravity (agy)",
            "installed": True,
            "signed_in": True,
            "models": ["gemini-4-hydrogen-high", "gemini-4-neon-low"],
            "default_model": "gemini-4-hydrogen-high",
        },
        {"id": "grok", "installed": True, "signed_in": False, "detail": "not signed in"},
    ],
    "checked_at": "2026-12-04T03:00:00Z",
}


def _store(values: dict[str, str]):
    """A settings store backed by a dict, so writes show up in later reads."""

    async def _get(key):
        return {"value": values[key], "value_type": "str"} if key in values else None

    async def _set(key, value, _type, _admin):
        values[key] = value

    async def _delete(key):
        values.pop(key, None)

    store = MagicMock()
    store.get_setting = AsyncMock(side_effect=_get)
    store.set_setting = AsyncMock(side_effect=_set)
    store.delete_setting = AsyncMock(side_effect=_delete)
    store.log_admin_action = AsyncMock()
    return store


@pytest.fixture
def no_bridge(monkeypatch, tmp_path):
    """An empty drop-in directory and no overrides: the deployment has no bridge."""
    monkeypatch.setenv(engines.ENV_AGENTS_DIR, str(tmp_path))
    monkeypatch.delenv(engines.ENV_AGENTS_URL, raising=False)
    monkeypatch.delenv(engines.ENV_AGENTS_TOKEN, raising=False)
    return tmp_path


@pytest.fixture
def bridge(no_bridge, monkeypatch):
    """The bridge has copied its address and token in, as an installed one does."""
    (no_bridge / "url").write_text("http://host.docker.internal:8791\n")
    (no_bridge / "token").write_text("t\n")
    monkeypatch.setattr(engines, "list_agents", AsyncMock(return_value=AGENTS))


@pytest.fixture
def make_app(mock_db_logger):
    def _build(values: dict[str, str], *, admin: bool = True):
        app = FastAPI()
        services = AppServices(router=MagicMock(), db_logger=mock_db_logger, routing_manager=None)
        services.operational_store = _store(values)
        app.state.services = services  # type: ignore[attr-defined]
        app.include_router(admin_router.router)
        if admin:
            app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
            app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
        return app, services.operational_store

    return _build


async def _call(app, method, path, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.request(method, path, **kwargs)


@pytest.mark.asyncio
async def test_the_agent_routes_need_an_administrator(make_app):
    app, _ = make_app({}, admin=False)
    assert (await _call(app, "GET", "/admin/usage-insights/agents")).status_code == 401
    assert (
        await _call(app, "POST", "/admin/usage-insights/agents/test", json={})
    ).status_code == 401


@pytest.mark.asyncio
async def test_the_settings_say_which_engine_runs(make_app, no_bridge):
    app, _ = make_app({ui._SETTING_API_KEY: "sk-abcd1234"})
    body = (await _call(app, "GET", "/admin/usage-insights/settings")).json()
    assert body["engine"] == "gateway"
    assert body["effective"] == ui._DEFAULT_MODEL
    assert (body["agents_configured"], body["problem"], body["agent"]) == (False, None, None)


@pytest.mark.asyncio
async def test_switching_to_an_agent_needs_the_bridge(make_app, no_bridge):
    app, store = make_app({ui._SETTING_API_KEY: "sk-x"})
    resp = await _call(
        app, "PUT", "/admin/usage-insights/settings", json={"engine": "agent", "agent": "agy"}
    )
    assert resp.status_code == 400
    assert engines.DEFAULT_AGENTS_DIR in resp.json()["detail"]
    store.set_setting.assert_not_called()


@pytest.mark.asyncio
async def test_switching_to_an_agent_saves_and_audits_the_choice(make_app, bridge):
    values = {ui._SETTING_API_KEY: "sk-x"}
    app, store = make_app(values)
    resp = await _call(
        app,
        "PUT",
        "/admin/usage-insights/settings",
        json={"engine": "agent", "agent": "agy", "agent_model": "gemini-4-neon-low"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert (body["engine"], body["agent"], body["agent_model"]) == (
        "agent",
        "agy",
        "gemini-4-neon-low",
    )
    assert (body["effective"], body["problem"], body["agents_configured"]) == (
        "agy:gemini-4-neon-low",
        None,
        True,
    )
    # The gateway key stays, for switching back.
    assert body["configured"] is True
    details = store.log_admin_action.await_args.kwargs["details"]
    assert (details["engine"], details["agent"], details["agent_model"]) == (
        "agent",
        "agy",
        "gemini-4-neon-low",
    )

    # '' clears the model (the agent's default), and the engine can switch back.
    resp = await _call(app, "PUT", "/admin/usage-insights/settings", json={"agent_model": ""})
    assert resp.json()["effective"] == "agy"
    resp = await _call(app, "PUT", "/admin/usage-insights/settings", json={"engine": "gateway"})
    assert (resp.json()["engine"], resp.json()["effective"]) == ("gateway", ui._DEFAULT_MODEL)
    assert values[engines.SETTING_AGENT] == "agy"


@pytest.mark.asyncio
async def test_an_unknown_or_malformed_agent_is_refused(make_app, bridge):
    app, store = make_app({})
    resp = await _call(
        app, "PUT", "/admin/usage-insights/settings", json={"engine": "agent", "agent": "codex"}
    )
    assert (resp.status_code, "codex" in resp.json()["detail"]) == (400, True)
    resp = await _call(
        app, "PUT", "/admin/usage-insights/settings", json={"engine": "agent", "agent": "Bad Id"}
    )
    assert resp.status_code == 400
    resp = await _call(app, "PUT", "/admin/usage-insights/settings", json={"engine": "agent"})
    assert "Choose the agent" in resp.json()["detail"]
    store.set_setting.assert_not_called()


@pytest.mark.asyncio
async def test_the_agents_are_listed(make_app, bridge):
    app, _ = make_app({})
    resp = await _call(app, "GET", "/admin/usage-insights/agents?refresh=true")
    assert resp.status_code == 200
    body = resp.json()
    assert [a["id"] for a in body["agents"]] == ["agy", "grok"]
    assert body["agents"][0]["models"] == ["gemini-4-hydrogen-high", "gemini-4-neon-low"]
    assert engines.list_agents.await_args.kwargs == {"refresh": True}


@pytest.mark.asyncio
async def test_the_agent_test_uses_the_configured_model_of_the_chosen_agent(
    make_app, bridge, monkeypatch
):
    seen = {}

    async def _test(only=None, *, models=None):
        seen.update(only=only, models=models)
        return [
            {
                "agent": "agy",
                "model": "gemini-4-neon-low",
                "ok": True,
                "latency_ms": 900,
                "reply": "OK",
            }
        ]

    monkeypatch.setattr(engines, "test_agents", _test)
    app, _ = make_app(
        {engines.SETTING_AGENT: "agy", engines.SETTING_AGENT_MODEL: "gemini-4-neon-low"}
    )
    resp = await _call(app, "POST", "/admin/usage-insights/agents/test", json={"agents": ["agy"]})
    assert resp.status_code == 200
    assert resp.json()["results"][0] == {
        "agent": "agy",
        "model": "gemini-4-neon-low",
        "ok": True,
        "latency_ms": 900,
        "reply": "OK",
        "error": None,
    }
    assert seen == {"only": ["agy"], "models": {"agy": "gemini-4-neon-low"}}


@pytest.mark.asyncio
async def test_the_analysis_runs_through_the_chosen_agent(
    make_app, bridge, mock_db_logger, monkeypatch
):
    conn = mock_db_logger.pool.acquire.return_value.__aenter__.return_value
    conn.fetch = AsyncMock(
        return_value=[
            {
                "timestamp": None,
                "model_id": "glm-5.1",
                "provider": "zhipu",
                "metadata": {"user_agent": "claude-cli/1.2.0"},
                "request_payload": {"messages": [{"role": "user", "content": "Fix foo.py"}]},
                "prompt": None,
            }
        ]
    )
    conn.execute = AsyncMock()
    gateway = AsyncMock()
    monkeypatch.setattr(ui, "_call_analysis_model", gateway)
    seen = {}

    async def _call_agent(engine, content, *, system_prompt, timeout_sec, user_agent):
        seen.update(label=engine.label, timeout=timeout_sec, content=content)
        return "## Usage\nMostly coding."

    monkeypatch.setattr(engines, "call_agent", _call_agent)
    app, _ = make_app(
        {
            engines.SETTING_ENGINE: "agent",
            engines.SETTING_AGENT: "claude",
            engines.SETTING_AGENT_MODEL: "claude-haiku-5-5",
        }
    )
    resp = await _call(app, "POST", "/admin/usage-insights/analyze", json={})
    assert resp.status_code == 200
    assert (resp.json()["model"], resp.json()["analysis"]) == (
        "claude:claude-haiku-5-5",
        "## Usage\nMostly coding.",
    )
    assert seen["label"] == "claude:claude-haiku-5-5"
    assert seen["timeout"] == engines.AGENT_INTERACTIVE_TIMEOUT_SEC
    assert "Fix foo.py" in seen["content"]
    gateway.assert_not_called()
