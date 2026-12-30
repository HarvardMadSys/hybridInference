"""The host owns the report gates, even for a router with no dependencies."""

from unittest.mock import Mock

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient

from serving.analytics import site_reports as host
from serving.servers.deps import verify_admin_access
from serving.servers.routers.research_auth import require_research_platform
from tests.fixtures.experiments import offer_experiments


@pytest.fixture(autouse=True)
def fresh_registry(monkeypatch):
    monkeypatch.setattr(host, "_reports", host._EMPTY)


def _report_router(path="/admin/report"):
    router = APIRouter()

    @router.get(path)
    def read():
        return {"report": "ready"}

    return router


def test_stored_settings_do_not_enable_reports_in_a_neutral_gateway():
    app = FastAPI()
    host.install_report_routes(app)
    scheduler = Mock()
    pool = Mock()
    host.schedule_reports(scheduler, pool)
    assert scheduler.mock_calls == []
    assert pool.mock_calls == []
    assert host.site_reports().panels() == {}
    with TestClient(app) as client:
        for path in (
            "/admin/usage-insights/settings",
            "/admin/user-portraits",
            "/admin/users/duplicate-accounts",
            "/admin/users/automation-scores",
            "/internal/research/experiments",
        ):
            assert client.get(path).status_code == 404


def test_the_host_installs_each_router_once_and_keeps_the_two_credentials_separate(monkeypatch):
    job = Mock()
    host.register_site_reports(
        host.SiteReports(
            user_portraits=host.AdminReport("Example", _report_router(), job),
            research_platform=_report_router("/data"),
            research_export=host.ResearchExport("Allowed fields", lambda _key, value: value),
        )
    )
    assert host.site_reports().panels() == {
        "user_portraits": "Example",
        "research_export": "Allowed fields",
    }
    app = FastAPI()
    host.install_report_routes(app)
    n_routes = len(app.routes)
    host.install_report_routes(app)
    assert len(app.routes) == n_routes

    def reject():
        raise HTTPException(403)

    app.dependency_overrides[verify_admin_access] = reject
    app.dependency_overrides[require_research_platform] = reject
    with TestClient(app) as client:
        assert client.get("/admin/report").status_code == 403
        # Research routes stay hidden until the deployment opts into experiments.
        assert client.get("/internal/research/data").status_code == 404
        offer_experiments(monkeypatch)
        assert client.get("/internal/research/data").status_code == 403
        app.dependency_overrides[verify_admin_access] = lambda: "admin"
        assert client.get("/admin/report").json() == {"report": "ready"}
        assert client.get("/internal/research/data").status_code == 403
        app.dependency_overrides[require_research_platform] = lambda: "platform"
        app.dependency_overrides[verify_admin_access] = reject
        assert client.get("/internal/research/data").json() == {"report": "ready"}
        assert client.get("/admin/report").status_code == 403
    scheduler, pool = Mock(), Mock()
    host.schedule_reports(scheduler, pool)
    job.assert_called_once_with(scheduler, pool)
    with pytest.raises(ValueError, match="already registered"):
        host.register_site_reports(host.SiteReports())


def test_a_partial_registration_never_activates_any_of_the_supplied_reports():
    with pytest.raises(ValueError, match="title and routes"):
        host.register_site_reports(
            host.SiteReports(
                automation_score=host.AdminReport("Example", _report_router()),
                usage_insights=host.AdminReport("Missing endpoints", APIRouter()),
            )
        )
    assert not host.site_reports().panels()
    with pytest.raises(ValueError, match="title"):
        host.register_site_reports(host.SiteReports(content_export="  "))
    host.register_site_reports(host.SiteReports())
    with pytest.raises(ValueError, match="already registered"):
        host.register_site_reports(host.SiteReports(content_export="Share text"))
