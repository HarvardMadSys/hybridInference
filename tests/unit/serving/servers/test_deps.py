"""Tests for dependency injection module."""

import sys
from pathlib import Path

# Add project root to Python path
project_root = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(project_root))

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from routing.routers import FixedRouter
from serving.servers.deps import (
    AppServices,
    get_current_user,
    get_db_pool,
    get_model_visibility_resolver,
    require_role,
)


class TestDependencyFunctions:
    """Test dependency injection functions."""

    async def test_db_pool_uses_only_the_general_pool(self):
        from serving.storage import DatabasePools

        db = DatabasePools({})
        db.pool, db.request_pool = object(), object()
        services = AppServices(router=FixedRouter(), db_pools=db)
        assert await get_db_pool(services) is db.pool
        assert await get_db_pool(AppServices(router=FixedRouter())) is None

    async def test_get_model_visibility_resolver(self, app_services):
        """Test get_model_visibility_resolver extracts resolver from services."""

        def mock_get_services():
            return app_services

        result = await get_model_visibility_resolver(mock_get_services())

        assert result is app_services.model_visibility_resolver


class TestRequireRoleDependency:
    """Test the role-based dependency factory."""

    def _make_app(self, role: str) -> FastAPI:
        """Build a small app whose current user has the given role."""
        app = FastAPI()

        async def override_current_user():
            return {"role": role, "email": "user@example.com"}

        app.dependency_overrides[get_current_user] = override_current_user

        @app.get("/protected")
        async def protected_route(user=Depends(require_role("internal"))):
            return {"role": user["role"]}

        return app

    def test_require_role_rejects_free_user(self):
        """free users should not pass an internal-gated dependency."""
        client = TestClient(self._make_app("free"))

        response = client.get("/protected")

        assert response.status_code == 403
        assert response.json()["detail"] == "Requires role 'internal' or higher."

    def test_require_role_allows_sufficient_roles(self):
        """internal and admin users should satisfy the dependency."""
        client = TestClient(self._make_app("internal"))

        response = client.get("/protected")

        assert response.status_code == 200
        assert response.json() == {"role": "internal"}


@pytest.mark.asyncio
async def test_a_console_session_carries_its_accounts_research_consent(monkeypatch):
    """A mirror test limited to consenting accounts reads it (serving/mirroring/filters.py)."""
    from datetime import datetime
    from unittest.mock import AsyncMock

    from serving.config.settings import get_settings
    from serving.utils.jwt import create_access_token

    monkeypatch.setattr(get_settings(), "jwt_secret_key", "test-secret-for-research-consent-long")
    consent = datetime.fromisoformat("2026-11-01T00:00:00+00:00")
    op_store = AsyncMock()
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "u1@example.com",
        "role": "free",
        "status": "active",
        "email_verified": True,
        "research_consent_at": consent,
    }
    token = create_access_token(user_id="u1", email="u1@example.com")

    user = await get_current_user("Bearer " + token, op_store)

    assert user["research_consent_at"] == consent


async def test_a_console_token_is_read_whatever_the_case_of_its_scheme(monkeypatch):
    from unittest.mock import AsyncMock

    from serving.config.settings import get_settings
    from serving.utils.jwt import create_access_token

    monkeypatch.setattr(get_settings(), "jwt_secret_key", "test-secret-for-the-scheme-case-long")
    op_store = AsyncMock()
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "u1@example.com",
        "role": "free",
        "status": "active",
        "email_verified": True,
    }
    token = create_access_token(user_id="u1", email="u1@example.com")

    assert (await get_current_user("bearer " + token, op_store))["user_id"] == "u1"


async def test_get_runtime_settings_is_async_and_reads_app_state():
    import inspect
    from types import SimpleNamespace

    from serving.config.runtime_settings import get_runtime_settings

    assert inspect.iscoroutinefunction(get_runtime_settings)
    rt = object()
    req = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(services=SimpleNamespace(runtime_settings=rt)))
    )
    assert await get_runtime_settings(req) is rt


async def test_verification_pending_still_checks_phone_only_unverified(monkeypatch):
    from serving.servers import auth as auth_mod

    called = False

    def _fail_rt():
        nonlocal called
        called = True
        raise AssertionError(
            "RuntimeSettings should not be queried for verified email or phone-only"
        )

    monkeypatch.setattr("serving.config.runtime_settings.get_runtime_settings_instance", _fail_rt)
    assert (
        await auth_mod._verification_pending({"email": "a@b.com", "email_verified": True}) is False
    )
    assert (
        await auth_mod._verification_pending(
            {"email": None, "phone": "+15551234567", "phone_verified": False}
        )
        is True
    )
    assert (
        await auth_mod._verification_pending(
            {"email": None, "phone": "+15551234567", "phone_verified": True}
        )
        is False
    )
    assert called is False
