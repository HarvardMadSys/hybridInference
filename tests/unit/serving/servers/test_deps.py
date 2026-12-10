"""Tests for dependency injection module."""

import sys
from pathlib import Path
from unittest.mock import MagicMock, Mock

# Add project root to Python path
project_root = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(project_root))

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

from routing.routers import FixedRouter
from serving.servers.deps import (
    AppServices,
    get_current_user,
    get_db_logger,
    get_model_visibility_resolver,
    get_router,
    get_services,
    require_role,
)
from serving.storage.database import DatabaseLogger


class TestAppServices:
    """Test AppServices dataclass."""

    def test_app_services_creation(self):
        """Test creating AppServices with all fields."""
        router = FixedRouter()
        db_logger = MagicMock(spec=DatabaseLogger)
        routing_manager = MagicMock()
        model_visibility_resolver = MagicMock()

        services = AppServices(
            router=router,
            db_logger=db_logger,
            routing_manager=routing_manager,
            model_visibility_resolver=model_visibility_resolver,
        )

        assert services.router is router
        assert services.db_logger is db_logger
        assert services.routing_manager is routing_manager
        assert services.model_visibility_resolver is model_visibility_resolver

    def test_app_services_with_defaults(self):
        """Test creating AppServices with only required fields."""
        router = FixedRouter()

        services = AppServices(router=router)

        assert services.router is router
        assert services.db_logger is None
        assert services.routing_manager is None
        assert services.model_visibility_resolver is None

    def test_app_services_type_annotations(self):
        """Test that AppServices has proper type annotations."""
        annotations = AppServices.__annotations__

        assert "router" in annotations
        assert "db_logger" in annotations
        assert "routing_manager" in annotations
        assert "model_visibility_resolver" in annotations


class TestDependencyFunctions:
    """Test dependency injection functions."""

    async def test_get_services(self, app_services):
        """Test get_services returns services from app.state."""
        app = FastAPI()
        app.state.services = app_services

        request = Mock(spec=Request)
        request.app = app

        result = await get_services(request)

        assert result is app_services

    async def test_get_router(self, app_services):
        """Test get_router extracts router from services."""

        # Create a mock that simulates the Depends behavior
        def mock_get_services():
            return app_services

        result = await get_router(mock_get_services())

        assert result is app_services.router

    async def test_get_db_logger(self, app_services):
        """Test get_db_logger extracts database logger from services."""

        def mock_get_services():
            return app_services

        result = await get_db_logger(mock_get_services())

        assert result is app_services.db_logger

    async def test_get_model_visibility_resolver(self, app_services):
        """Test get_model_visibility_resolver extracts resolver from services."""

        def mock_get_services():
            return app_services

        result = await get_model_visibility_resolver(mock_get_services())

        assert result is app_services.model_visibility_resolver

    async def test_get_model_visibility_resolver_when_none(self):
        """Test get_model_visibility_resolver returns None when not configured."""
        services = AppServices(router=FixedRouter())

        def mock_get_services():
            return services

        result = await get_model_visibility_resolver(mock_get_services())

        assert result is None

    async def test_get_db_logger_when_none(self):
        """Test get_db_logger returns None when not configured."""
        services = AppServices(router=FixedRouter())

        def mock_get_services():
            return services

        result = await get_db_logger(mock_get_services())

        assert result is None


class TestDependencyIntegration:
    """Test dependency injection in FastAPI context."""

    def test_dependencies_in_fastapi_route(self, app_services):
        """Test using dependencies in actual FastAPI routes."""
        from fastapi import Depends

        app = FastAPI()
        app_services.model_visibility_resolver = Mock()
        app.state.services = app_services

        @app.get("/test-router")
        def test_router_endpoint(router: FixedRouter = Depends(get_router)):
            return {"has_router": router is not None}

        @app.get("/test-logger")
        def test_logger_endpoint(logger=Depends(get_db_logger)):
            return {"has_logger": logger is not None}

        @app.get("/test-model-visibility")
        def test_model_visibility_endpoint(resolver=Depends(get_model_visibility_resolver)):
            return {"has_resolver": resolver is not None}

        client = TestClient(app)

        # Test router dependency
        response = client.get("/test-router")
        assert response.status_code == 200
        assert response.json()["has_router"] is True

        # Test db logger dependency
        response = client.get("/test-logger")
        assert response.status_code == 200
        assert response.json()["has_logger"] is True

        response = client.get("/test-model-visibility")
        assert response.status_code == 200
        assert response.json()["has_resolver"] is True

    async def test_dependencies_with_missing_state(self):
        """Test that dependencies fail gracefully when app.state is not set."""
        app = FastAPI()
        # Don't set app.state.services

        request = Mock(spec=Request)
        request.app = app

        with pytest.raises(AttributeError):
            await get_services(request)

    def test_nested_dependency_chain(self, app_services):
        """Test that nested dependencies work correctly."""
        from fastapi import Depends

        app = FastAPI()
        app.state.services = app_services

        # Create a route that uses nested dependencies
        @app.get("/test-nested")
        def test_nested_endpoint(
            services: AppServices = Depends(get_services),
            router: FixedRouter = Depends(get_router),
        ):
            return {
                "services_router_match": services.router is router,
                "router_routes": len(router.routes),
            }

        client = TestClient(app)

        response = client.get("/test-nested")
        assert response.status_code == 200
        data = response.json()
        assert data["services_router_match"] is True
        assert data["router_routes"] >= 0


class TestDependencyEdgeCases:
    """Test edge cases and error conditions."""

    async def test_get_services_with_none_state(self):
        """Test get_services when app.state exists but services is None."""
        app = FastAPI()
        app.state.services = None

        request = Mock(spec=Request)
        request.app = app

        result = await get_services(request)

        assert result is None

    def test_dependency_with_async_route(self, app_services):
        """Test dependencies work with async routes."""
        from fastapi import Depends

        app = FastAPI()
        app.state.services = app_services

        @app.get("/test-async")
        async def test_async_endpoint(router: FixedRouter = Depends(get_router)):
            return {"is_router": isinstance(router, FixedRouter)}

        client = TestClient(app)

        response = client.get("/test-async")
        assert response.status_code == 200
        assert response.json()["is_router"] is True

    def test_multiple_requests_share_services(self, app_services):
        """Test that multiple requests share the same services instance."""
        from fastapi import Depends

        app = FastAPI()
        app.state.services = app_services

        service_ids = []

        @app.get("/test-shared")
        def test_shared_endpoint(services: AppServices = Depends(get_services)):
            service_ids.append(id(services))
            return {"service_id": id(services)}

        client = TestClient(app)

        # Make multiple requests
        response1 = client.get("/test-shared")
        response2 = client.get("/test-shared")

        assert response1.status_code == 200
        assert response2.status_code == 200

        # Services should be the same instance
        assert service_ids[0] == service_ids[1]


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

    @pytest.mark.parametrize("role", ["internal", "admin"])
    def test_require_role_allows_sufficient_roles(self, role: str):
        """internal and admin users should satisfy the dependency."""
        client = TestClient(self._make_app(role))

        response = client.get("/protected")

        assert response.status_code == 200
        assert response.json() == {"role": role}


@pytest.mark.asyncio
@pytest.mark.parametrize("consented", [None, "2026-11-01T00:00:00+00:00"])
async def test_a_console_session_carries_its_accounts_research_consent(consented, monkeypatch):
    """A mirror test limited to consenting accounts reads it (serving/mirroring/filters.py)."""
    from datetime import datetime
    from unittest.mock import AsyncMock

    from serving.config.settings import get_settings
    from serving.utils.jwt import create_access_token

    monkeypatch.setattr(get_settings(), "jwt_secret_key", "test-secret-for-research-consent-long")
    consent = None if consented is None else datetime.fromisoformat(consented)
    op_store = AsyncMock()
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "u1@example.com",
        "role": "free",
        "status": "active",
        "email_verified": True,
        "research_consent_at": consent,
    }
    token, _ = create_access_token(user_id="u1", email="u1@example.com")

    user = await get_current_user("Bearer " + token, op_store)

    assert user["research_consent_at"] == consent
