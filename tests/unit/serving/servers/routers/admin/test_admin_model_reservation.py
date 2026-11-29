"""Admin's reservation of a model for applications (PUT /admin/models/{id}/reservation).

The endpoint rewrites one model's entries of API_KEY_AUTHORIZATION_RESERVED_MODELS
through the configuration store's own update, after the administrator confirmed
it. These stand in for the confirmation and the store, and check what the
endpoint asks of each and what it answers.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.config.model_visibility import ModelVisibilityResolver
from serving.reserved_models import ENV_APPLICATION_SECRETS, ENV_RESERVED_MODELS
from serving.servers.deps import AppServices
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import model_visibility

AGENT = "agent.example.org"
OTHER = "other.example.org"
SECRET = "s3cret-" + "a" * 32
AUTH = {"Authorization": "Bearer test-admin"}


def _adapter(model_id: str) -> MagicMock:
    adapter = MagicMock()
    adapter.config.id = model_id
    return adapter


@pytest.fixture
def store(monkeypatch):
    """The configuration store: what update() was given, applied as the real one applies it."""
    calls: list[dict] = []

    async def update(values, new_secrets=None, *, updated_by, expected_version=None):
        calls.append({"values": dict(values), "updated_by": updated_by})
        for key, value in values.items():
            monkeypatch.setenv(key, value)
        return [SimpleNamespace(key=key) for key in values]

    monkeypatch.setattr(model_visibility.app_config, "update", update)
    return calls


@pytest.fixture
def confirm(monkeypatch):
    confirm = AsyncMock()
    monkeypatch.setattr(model_visibility, "confirm_administrator", confirm)
    return confirm


@pytest.fixture
def audit(monkeypatch):
    audit = AsyncMock()
    monkeypatch.setattr(model_visibility, "log_config_changes", audit)
    return audit


@pytest.fixture
async def client(monkeypatch, store, confirm, audit):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    monkeypatch.setenv(
        "API_KEY_AUTHORIZATION_CALLBACKS",
        f"https://{AGENT}/settings/models/connected, https://{OTHER}/cb",
    )
    monkeypatch.setenv(ENV_APPLICATION_SECRETS, f"{AGENT}={SECRET}")
    monkeypatch.setenv(ENV_RESERVED_MODELS, f"{AGENT}=kept-model, gone.example.org=kept-model")

    op_store = MagicMock()
    op_store.list_model_visibility_overrides = AsyncMock(return_value=[])
    op_store.get_model_visibility_override = AsyncMock(return_value=None)
    router = FixedRouter()
    for model_id in ("chat-model", "kept-model"):
        router.register_route(model_id, [(_adapter(model_id), 1.0)], required_role="internal")

    app = FastAPI()
    app.state.services = AppServices(
        router=router,
        operational_store=op_store,
        model_visibility_resolver=ModelVisibilityResolver(op_store),
        db_logger=MagicMock(),
        log_store=MagicMock(),
    )
    app.include_router(admin_router.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _reserve(client, model_id: str, *applications: str, password: str | None = "pw"):
    return await client.put(
        f"/admin/models/{model_id}/reservation",
        headers=AUTH,
        json={"applications": list(applications), "password": password},
    )


async def test_the_listing_shows_whom_each_model_is_reserved_for(client):
    body = (await client.get("/admin/models/visibility", headers=AUTH)).json()

    reserved = {model["model_id"]: model["reserved_for"] for model in body["models"]}
    assert reserved == {"chat-model": [], "kept-model": [AGENT, "gone.example.org"]}
    assert body["applications"] == [
        {"application": AGENT, "secret_configured": True, "listed": True},
        # Named by a reservation but no longer listed: it can only be removed.
        {"application": "gone.example.org", "secret_configured": False, "listed": False},
        {"application": OTHER, "secret_configured": False, "listed": True},
    ]


async def test_reserving_a_model_rewrites_its_entries_and_keeps_the_rest(
    client, store, confirm, audit
):
    response = await _reserve(client, "chat-model", AGENT, OTHER.upper())

    assert response.status_code == 200, response.text
    assert response.json()["reserved_for"] == [AGENT, OTHER]
    assert response.json()["effective_required_role"] == "internal"
    [call] = store
    assert call["values"] == {
        ENV_RESERVED_MODELS: f"{AGENT}=kept-model,gone.example.org=kept-model,"
        f"{AGENT}=chat-model,{OTHER}=chat-model"
    }
    assert call["updated_by"]
    # Confirmed first, as any security setting, with the password given.
    assert confirm.await_args.args[2] == "pw"
    assert "chat-model" in confirm.await_args.kwargs["action"]
    audit.assert_awaited_once()


async def test_an_empty_list_removes_the_reservation(client, store):
    response = await _reserve(client, "kept-model")

    assert response.status_code == 200, response.text
    assert response.json()["reserved_for"] == []
    assert store[0]["values"] == {ENV_RESERVED_MODELS: ""}


async def test_an_unlisted_application_can_be_removed_but_not_added(client, store, confirm):
    kept = await _reserve(client, "kept-model", AGENT)
    assert kept.status_code == 200 and kept.json()["reserved_for"] == [AGENT]

    added = await _reserve(client, "chat-model", "gone.example.org")
    assert added.status_code == 400
    assert "not an application listed" in added.json()["detail"]
    assert len(store) == 1


async def test_nothing_is_written_before_the_administrator_confirms(client, store, confirm):
    confirm.side_effect = HTTPException(status_code=400, detail="Your password is wrong.")

    response = await _reserve(client, "chat-model", AGENT, password="wrong")

    assert response.status_code == 400 and store == []


async def test_saving_what_is_already_there_writes_nothing(client, store, audit):
    response = await _reserve(client, "kept-model", AGENT, "gone.example.org")

    assert response.status_code == 200 and store == []
    audit.assert_not_awaited()


async def test_an_unknown_model_is_refused(client, store, confirm):
    response = await _reserve(client, "no-such-model", AGENT)

    assert response.status_code == 404 and store == []
    confirm.assert_not_awaited()


async def test_a_refusal_of_the_store_is_answered_as_it_was_given(client, monkeypatch):
    async def refuse(*_args, **_kwargs):
        raise model_visibility.app_config.ConfigUpdateError(409, "The configuration changed.")

    monkeypatch.setattr(model_visibility.app_config, "update", refuse)

    response = await _reserve(client, "chat-model", AGENT)

    assert response.status_code == 409
