"""``features.organizations``: a deployment can turn organizations off, and on again."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from serving import organizations
from serving.config.distribution import get_distribution_config
from serving.servers import deps
from serving.servers.routers import organization as console, user_routes
from serving.servers.routers.admin import (
    organization_pages as pages,
    organizations as admin_routes,
)
from serving.storage.base import OrganizationsUnavailableError


def _site(features: dict | None = None) -> str:
    document: dict = {"schema_version": 1, "distribution": {"id": "team"}}
    if features is not None:
        document["features"] = features
    return json.dumps(document)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("SITE_CONFIGURATION", raising=False)
    get_distribution_config.cache_clear()
    yield
    get_distribution_config.cache_clear()


def _configure(monkeypatch, value: str) -> None:
    monkeypatch.setenv("SITE_CONFIGURATION", value)
    get_distribution_config.cache_clear()


def test_organizations_are_on_without_a_site_document():
    assert organizations.enabled() is True


@pytest.mark.parametrize("features", [None, {}, {"organizations": None}, {"organizations": True}])
def test_organizations_are_on_unless_the_site_document_says_false(monkeypatch, features):
    _configure(monkeypatch, _site(features))
    assert organizations.enabled() is True


def test_false_turns_organizations_off(monkeypatch):
    _configure(monkeypatch, _site({"organizations": False}))
    assert organizations.enabled() is False
    with pytest.raises(HTTPException) as refused:
        organizations.require_enabled()
    assert refused.value.status_code == 404
    assert refused.value.detail == organizations.DISABLED_DETAIL


def test_an_invalid_site_document_keeps_organizations_on(monkeypatch):
    # The platform administrator must still reach a suspended organization.
    _configure(monkeypatch, "invalid")
    assert organizations.enabled() is True


@pytest.mark.parametrize(
    ("value", "off"),
    [
        (_site({"organizations": False}), True),
        (_site({"organizations": True}), False),
        (_site({"organizations": None}), False),
        (_site({}), False),
        (_site(), False),
        ("not json", False),
        ("[]", False),
        ('{"features": []}', False),
        ("", False),
        (None, False),
        (False, False),
    ],
)
def test_turns_off_reads_only_an_explicit_false(value, off):
    assert organizations.turns_off(value) is off


@pytest.mark.asyncio
async def test_turning_off_is_refused_while_an_organization_exists():
    store = AsyncMock()
    store.list_organization_names.return_value = [
        {"id": f"org_{n}", "name": f"Org {n}"} for n in range(7)
    ]
    with pytest.raises(HTTPException) as refused:
        await organizations.refuse_turning_off(store, _site({"organizations": False}))
    assert refused.value.status_code == 409
    # The console matches this sentence to mark its Organizations switch.
    assert refused.value.detail.startswith(
        "Organizations cannot be turned off while one exists. Delete each organization first ("
    )
    assert "Org 0" in refused.value.detail
    assert "and 2 more" in refused.value.detail


@pytest.mark.asyncio
async def test_turning_off_is_allowed_without_organizations():
    store = AsyncMock()
    store.list_organization_names.return_value = []
    await organizations.refuse_turning_off(store, _site({"organizations": False}))
    store.list_organization_names.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_store_that_keeps_no_organizations_has_none_to_refuse_for():
    store = AsyncMock()
    store.list_organization_names.side_effect = OrganizationsUnavailableError()
    await organizations.refuse_turning_off(store, _site({"organizations": False}))


@pytest.mark.asyncio
async def test_a_store_that_cannot_answer_now_is_not_taken_for_none():
    store = AsyncMock()
    store.list_organization_names.side_effect = RuntimeError("busy")
    with pytest.raises(RuntimeError):
        await organizations.refuse_turning_off(store, _site({"organizations": False}))


@pytest.mark.asyncio
async def test_a_document_that_keeps_organizations_on_reads_nothing():
    store = AsyncMock()
    await organizations.refuse_turning_off(store, _site({"organizations": True}))
    await organizations.refuse_turning_off(store, None)
    store.list_organization_names.assert_not_awaited()


@pytest.fixture
async def client():
    """The routes of organizations, with whoever calls admitted."""
    app = FastAPI()
    app.include_router(admin_routes.router)
    app.include_router(pages.router)
    app.include_router(console.router)

    store = AsyncMock()
    store.get_organization_membership.return_value = {
        "organization_id": "org_1",
        "organization_name": "Example University",
        "role": "admin",
    }
    store.get_organization.return_value = {"id": "org_1", "name": "Example University"}
    store.list_organization_names.return_value = []

    async def admitted():
        return "admin"

    async def caller():
        return {"user_id": "user_1"}

    app.dependency_overrides[deps.verify_admin_access] = admitted
    app.dependency_overrides[deps.get_current_user] = caller
    app.dependency_overrides[deps.get_operational_store] = lambda: store
    app.dependency_overrides[deps.get_admin_audit_actor] = lambda: None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/admin/organizations"),
        ("GET", "/admin/organizations/names"),
        ("POST", "/admin/organizations"),
        ("GET", "/admin/organizations/org_1"),
        ("POST", "/admin/organizations/org_1/suspend"),
        ("GET", "/admin/organizations/org_1/members"),
        ("GET", "/user/organization"),
        ("GET", "/user/organization/members"),
    ],
)
async def test_each_route_of_organizations_answers_404_while_they_are_off(
    client, monkeypatch, method, path
):
    _configure(monkeypatch, _site({"organizations": False}))
    resp = await client.request(method, path, json={})
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == organizations.DISABLED_DETAIL


@pytest.mark.asyncio
async def test_the_routes_of_organizations_answer_while_they_are_on(client, monkeypatch):
    _configure(monkeypatch, _site({"organizations": True}))
    resp = await client.get("/admin/organizations/names")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"organizations": []}


@pytest.mark.asyncio
async def test_the_console_gate_runs_before_the_membership_is_read(monkeypatch):
    # require_organization_admin is what each console route admits through.
    _configure(monkeypatch, _site({"organizations": False}))
    store = AsyncMock()
    with pytest.raises(HTTPException) as refused:
        await deps.require_organization_admin(
            request=None, current_user={"user_id": "user_1"}, op_store=store
        )
    assert refused.value.status_code == 404
    store.get_organization_membership.assert_not_called()


def test_the_admin_router_carries_the_gate():
    gates = {dependency.dependency for dependency in admin_routes.router.dependencies}
    assert organizations.require_enabled in gates


@pytest.mark.asyncio
@pytest.mark.parametrize("off", [False, True], ids=["on", "off"])
async def test_the_profile_names_no_organization_while_they_are_off(monkeypatch, off):
    if off:
        _configure(monkeypatch, _site({"organizations": False}))
    store = AsyncMock()
    store.get_user_by_id.return_value = {
        "id": "user_1",
        "email": "a@example.edu",
        "user_name": "a",
        "role": "free",
        "status": "active",
        "email_verified": True,
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "last_login_at": None,
        "password_hash": None,
        "preferences": None,
    }
    store.get_user_avatar.return_value = None
    store.get_organization_membership.return_value = {
        "organization_id": "org_1",
        "organization_name": "Example University",
        "role": "admin",
    }
    monkeypatch.setattr(user_routes.sso_accounts, "account_provider", AsyncMock(return_value=None))

    info = await user_routes.get_current_user_info(
        current_user={"user_id": "user_1"}, op_store=store
    )

    if off:
        assert info.organization is None
    else:
        assert info.organization is not None
        assert info.organization.role == "admin"
