"""Tests for admin runtime settings endpoints."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.auto_mode import AutoMode
from serving.config.runtime_settings import RuntimeSettings
from serving.servers.deps import AppServices
from serving.servers.routers import admin as admin_router
from tests.fixtures.application_documents import seed_site


@pytest.fixture
def mock_stores():
    op_store = MagicMock()
    op_store.get_setting = AsyncMock(return_value=None)
    op_store.set_setting = AsyncMock()
    op_store.list_settings = AsyncMock(return_value=[])
    op_store.log_admin_action = AsyncMock()
    op_store.list_signup_allowed_domains = AsyncMock(return_value=[])
    return op_store


@pytest.fixture
async def admin_client(monkeypatch, mock_stores):
    op_store = mock_stores
    app = FastAPI(title="Admin Settings Test")

    services = AppServices(
        router=MagicMock(),
        db_pools=MagicMock(),
        operational_store=op_store,
        log_store=MagicMock(),
        runtime_settings=RuntimeSettings(op_store),
    )
    app.state.services = services
    app.include_router(admin_router.router)

    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://test")

    mock_log_action = AsyncMock()
    monkeypatch.setattr("serving.servers.routers.admin.settings.log_admin_action", mock_log_action)
    # These tests are about values; the administrator's confirmation of a
    # guarded setting, which ADMIN_TOKEN cannot give, has its own
    # (test_admin_settings_reauth).
    monkeypatch.setattr("serving.servers.routers.admin.settings.confirm_administrator", AsyncMock())
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")

    try:
        yield client, op_store, mock_log_action
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    ["experiments_enabled", "experiments_max_in_flight"],
)
async def test_experiment_settings_are_only_the_experiments_apis(admin_client, key):
    """The Experiments API confirms turning experiments on; this endpoint could not."""
    client, op_store, _ = admin_client
    headers = {"Authorization": "Bearer test-admin"}

    listed = await client.get("/admin/settings", headers=headers)
    assert key not in {item["key"] for item in listed.json()["settings"]}

    value = True if key == "experiments_enabled" else 5
    response = await client.patch(f"/admin/settings/{key}", json={"value": value}, headers=headers)

    assert response.status_code == 404
    op_store.set_setting.assert_not_called()


@pytest.mark.asyncio
async def test_list_settings_offers_the_auto_mode_switch_only_with_auto_models(admin_client):
    client, _op_store, _ = admin_client
    headers = {"Authorization": "Bearer test-admin"}

    async def keys() -> set[str]:
        response = await client.get("/admin/settings", headers=headers)
        assert response.status_code == 200
        return {item["key"] for item in response.json()["settings"]}

    # No auto: section in the model registry, so the switch has nothing to serve.
    assert "auto_mode_enabled" not in await keys()
    client._transport.app.state.services.auto_mode = MagicMock(spec=AutoMode)
    assert "auto_mode_enabled" in await keys()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "default"),
    [
        ("analytics_token_usage_enabled", True),
        ("analytics_growth_rate_enabled", False),
    ],
)
async def test_analytics_visibility_settings_persist_for_a_new_reader(admin_client, key, default):
    client, op_store, log_action = admin_client
    headers = {"Authorization": "Bearer test-admin"}
    rows = {}

    async def get_setting(name):
        return rows.get(name)

    async def set_setting(name, value, value_type, updated_by):
        rows[name] = {"key": name, "value": value, "value_type": value_type}

    async def list_settings():
        return list(rows.values())

    op_store.get_setting.side_effect = get_setting
    op_store.list_settings.side_effect = list_settings
    op_store.set_setting.side_effect = set_setting

    async def listed_value():
        response = await client.get("/admin/settings", headers=headers)
        assert response.status_code == 200
        return next(item for item in response.json()["settings"] if item["key"] == key)

    initial = await listed_value()
    assert initial["value"] is default
    assert initial["default_value"] is default
    assert initial["value_type"] == "bool"

    for enabled in (not default, default):
        response = await client.patch(
            f"/admin/settings/{key}", json={"value": enabled}, headers=headers
        )
        assert response.status_code == 200
        assert response.json()["value"] is enabled
        assert (await listed_value())["value"] is enabled
        # A fresh reader proves the value survives beyond the writer's cache.
        client._transport.app.state.services.runtime_settings = RuntimeSettings(op_store)
        assert (await listed_value())["value"] is enabled

    assert log_action.await_count == 2


@pytest.mark.asyncio
async def test_cannot_enable_signup_against_active_manifest(admin_client, monkeypatch, tmp_path):
    from serving.config.settings import get_settings

    client, op_store, log_action = admin_client
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(
        "schema_version: 1\ndistribution: {id: example}\nfeatures: {public_signup: false}\n"
    )
    seed_site(monkeypatch, manifest)
    get_settings.cache_clear()

    response = await client.patch(
        "/admin/settings/signup_enabled",
        json={"value": True},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 400
    assert "manifest" in response.json()["detail"]
    op_store.set_setting.assert_not_awaited()
    log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_unknown_setting_returns_404(admin_client):
    client, _, _ = admin_client

    response = await client.patch(
        "/admin/settings/nonexistent_key",
        json={"value": True},
        headers={"Authorization": "Bearer test-admin"},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_update_wrong_type_returns_400(admin_client):
    client, _, _ = admin_client

    response = await client.patch(
        "/admin/settings/signup_enabled",
        json={"value": "not_a_bool"},
        headers={"Authorization": "Bearer test-admin"},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        pytest.param("PATCH", "/admin/settings/signup_enabled", {"value": False}, id="update"),
        pytest.param("GET", "/admin/settings", None, id="list"),
    ],
)
async def test_settings_routes_require_admin_auth(admin_client, method, path, body):
    client, _, _ = admin_client

    response = await client.request(method, path, json=body)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_settings_includes_user_concurrency_keys(admin_client):
    """All five user_concurrency_<role> keys are exposed via /admin/settings."""
    client, op_store, _ = admin_client
    op_store.get_setting = AsyncMock(return_value=None)

    response = await client.get(
        "/admin/settings",
        headers={"Authorization": "Bearer test-admin"},
    )
    assert response.status_code == 200
    keys = {item["key"] for item in response.json()["settings"]}
    assert {
        "user_concurrency_free",
        "user_concurrency_pro",
        "user_concurrency_internal",
        "user_concurrency_admin",
    }.issubset(keys)


@pytest.mark.asyncio
async def test_update_user_concurrency_admin_below_min_returns_400(admin_client):
    """Negative caps are rejected; the admin floor is 0 (= unlimited)."""
    client, _, _ = admin_client

    response = await client.patch(
        "/admin/settings/user_concurrency_admin",
        json={"value": -1},
        headers={"Authorization": "Bearer test-admin"},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_update_user_concurrency_admin_at_min_succeeds(admin_client):
    """0 is the 'unlimited' sentinel and is accepted for the admin cap."""
    client, op_store, _ = admin_client
    op_store.get_setting.return_value = None

    response = await client.patch(
        "/admin/settings/user_concurrency_admin",
        json={"value": 0},
        headers={"Authorization": "Bearer test-admin"},
    )
    assert response.status_code == 200
    assert response.json()["value"] == 0


@pytest.mark.asyncio
async def test_update_int_setting_rejects_bool(admin_client):
    """JSON booleans must not be accepted for int settings (bool is a subclass
    of int in Python; without the explicit guard we'd persist ``"True"`` and
    later fail to coerce it back to int)."""
    client, _, _ = admin_client

    response = await client.patch(
        "/admin/settings/user_concurrency_free",
        json={"value": True},
        headers={"Authorization": "Bearer test-admin"},
    )
    assert response.status_code == 400
    assert "integer" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_update_float_setting_rejects_bool(monkeypatch, admin_client):
    """Same guard applies to float settings."""
    from serving.config import runtime_settings as rs_mod

    monkeypatch.setitem(
        rs_mod.RUNTIME_SETTINGS_REGISTRY,
        "_test_float_setting",
        {"type": "float", "default": 1.0, "description": "Test-only float"},
    )
    client, _, _ = admin_client

    response = await client.patch(
        "/admin/settings/_test_float_setting",
        json={"value": False},
        headers={"Authorization": "Bearer test-admin"},
    )
    assert response.status_code == 400
    assert "numeric" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_update_float_setting_rejects_a_non_finite_number(admin_client):
    """NaN passes every bound, all its comparisons being false.

    Stored as the default daily quota, it is seeded onto new keys, and no spend
    is ever over a NaN quota.
    """
    client, op_store, _ = admin_client

    response = await client.patch(
        "/admin/settings/user_daily_quota_free",
        content='{"value": NaN}',
        headers={"Authorization": "Bearer test-admin", "Content-Type": "application/json"},
    )

    assert response.status_code == 400
    assert "finite" in response.json()["detail"].lower()
    op_store.set_setting.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["log_rejected_requests", "log_synthetic_probes"])
async def test_list_settings_includes_a_logging_switch(admin_client, key):
    """The bool logging switches are exposed via /admin/settings, off by default."""
    client, op_store, _ = admin_client
    op_store.get_setting = AsyncMock(return_value=None)

    response = await client.get(
        "/admin/settings",
        headers={"Authorization": "Bearer test-admin"},
    )
    assert response.status_code == 200
    by_key = {item["key"]: item for item in response.json()["settings"]}
    assert key in by_key
    assert by_key[key]["value_type"] == "bool"
    assert by_key[key]["default_value"] is False


@pytest.mark.asyncio
async def test_a_setting_with_choices_lists_them_and_takes_no_other_value(admin_client):
    client, op_store, _ = admin_client
    headers = {"Authorization": "Bearer test-admin"}

    listed = (await client.get("/admin/settings", headers=headers)).json()["settings"]
    item = next(item for item in listed if item["key"] == "playground_min_role")
    assert (item["value"], item["default_value"]) == ("internal", "internal")
    assert item["choices"] == ["free", "pro", "internal"]

    for refused in ("everyone", "admin", "", True, None):
        response = await client.patch(
            "/admin/settings/playground_min_role", json={"value": refused}, headers=headers
        )
        assert response.status_code == 400, refused
    op_store.set_setting.assert_not_awaited()

    response = await client.patch(
        "/admin/settings/playground_min_role", json={"value": "free"}, headers=headers
    )
    assert response.status_code == 200
    assert response.json()["value"] == "free"
    assert op_store.set_setting.await_args.args[:3] == ("playground_min_role", "free", "str")


@pytest.mark.asyncio
async def test_an_integer_no_float_holds_is_refused(admin_client):
    """``math.isfinite`` raises on it, which answered 500."""
    client, op_store, _ = admin_client

    response = await client.patch(
        "/admin/settings/user_concurrency_free",
        json={"value": 10**400},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 400
    op_store.set_setting.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_audit_record_names_the_value_that_was_in_force(admin_client):
    """A stored ``on`` reads as true, so it is what the change is recorded against."""
    client, op_store, log_action = admin_client
    op_store.get_setting = AsyncMock(return_value={"value": "on", "value_type": "bool"})

    response = await client.patch(
        "/admin/settings/signup_enabled",
        json={"value": False},
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    assert log_action.await_args.kwargs["details"]["old_value"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value_type", "text"),
    [("user_concurrency_free", "int", ""), ("user_daily_quota_free", "float", "nan")],
)
async def test_a_setting_that_does_not_read_can_be_listed_and_repaired(
    admin_client, key, value_type, text
):
    client, op_store, log_action = admin_client
    headers = {"Authorization": "Bearer test-admin"}

    row = {"key": key, "value": text, "value_type": value_type}

    async def stored(name):
        return row if name == key else None

    op_store.get_setting = AsyncMock(side_effect=stored)
    op_store.list_settings = AsyncMock(return_value=[row])

    listed = await client.get("/admin/settings", headers=headers)
    assert listed.status_code == 200
    assert {item["key"]: item["value"] for item in listed.json()["settings"]}[key] == text
    repaired = await client.patch(f"/admin/settings/{key}", json={"value": 3}, headers=headers)
    assert repaired.status_code == 200
    # As text: PostgreSQL refuses a NaN in the record's JSON.
    assert log_action.await_args.kwargs["details"]["old_value"] == text
