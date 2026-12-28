"""``features.experiments``: experiments are opt-in, and off they copy nothing and answer 404.

A deployment that never set ``features.experiments: true`` must not run a
shadow, whatever the ``experiments_enabled`` kill switch and the stored
experiments say, and its experiment routes, Admin's and the research
platform's, must not exist for it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from serving.config.distribution import get_distribution_config
from serving.config.experiments import EXPERIMENTS_ENABLED_KEY
from serving.experiments import (
    DISABLED_DETAIL,
    edge,
    feature_enabled,
    require_feature_enabled,
)
from serving.servers import deps
from serving.servers.routers import research
from serving.servers.routers.admin import experiments as admin_experiments
from tests.fixtures.experiments import (
    CANDIDATE,
    MODEL,
    FakeSettings,
    Upstream,
    gateway,
    model_config,
    offer_experiments,
    until,
)

_CHAT = {"model": MODEL, "messages": [{"role": "user", "content": "Hi"}]}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.delenv("SITE_CONFIGURATION", raising=False)
    monkeypatch.delenv("SITE_BRANDING", raising=False)
    get_distribution_config.cache_clear()
    yield
    get_distribution_config.cache_clear()


def _candidate(gate: asyncio.Event | None = None) -> Upstream:
    return Upstream(model_config("candidate"), text="B answer", gate=gate)


# -- the switch -------------------------------------------------------------------


def test_experiments_are_off_without_a_site_configuration():
    assert feature_enabled() is False
    with pytest.raises(HTTPException) as refused:
        require_feature_enabled()
    assert (refused.value.status_code, refused.value.detail) == (404, DISABLED_DETAIL)


@pytest.mark.parametrize(("on", "enabled"), [(None, False), (False, False), (True, True)])
def test_only_an_explicit_true_turns_experiments_on(monkeypatch, on, enabled):
    offer_experiments(monkeypatch, on)
    assert feature_enabled() is enabled
    if enabled:
        require_feature_enabled()


def test_a_site_document_that_does_not_validate_keeps_experiments_off(monkeypatch):
    monkeypatch.setenv(
        "SITE_CONFIGURATION",
        json.dumps({"schema_version": 1, "distribution": {"id": "x"}, "features": {"x": 1}}),
    )
    get_distribution_config.cache_clear()
    assert feature_enabled() is False


# -- the data plane ---------------------------------------------------------------


@pytest.mark.parametrize("on", [None, False])
async def test_off_the_runner_copies_nothing_even_with_the_kill_switch_on(monkeypatch, on):
    offer_experiments(monkeypatch, on)
    settings = FakeSettings(**{EXPERIMENTS_ENABLED_KEY: True})
    gw = await gateway(_candidate(), settings=settings)
    try:
        assert gw.runner.watching() is False
        assert gw.runner.status()["enabled"] is False
        # The copy point hands the runner nothing.
        assert edge._runner(gw.services) is None
        transport = ASGITransport(app=gw.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/v1/chat/completions", json=_CHAT)
        assert response.status_code == 200, response.text
        assert response.json()["choices"][0]["message"]["content"] == "A answer"
        assert gw.runner.running == ()
    finally:
        await gw.close()
    assert gw.store.rows == []
    assert not gw.runner.counts


async def test_on_the_runner_copies_as_the_kill_switch_says(monkeypatch):
    offer_experiments(monkeypatch)
    candidate = _candidate()
    gw = await gateway(candidate)
    try:
        assert gw.runner.watching() is True
        assert edge._runner(gw.services) is gw.runner
        transport = ASGITransport(app=gw.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/v1/chat/completions", json=_CHAT)
        assert response.status_code == 200, response.text
        await until(lambda: bool(candidate.calls))
        await gw.shadows_end()
    finally:
        await gw.close()
    assert gw.runner.counts["shadowed"] == 1


async def test_turning_experiments_off_cancels_the_shadows_in_flight(monkeypatch):
    offer_experiments(monkeypatch)
    gate = asyncio.Event()
    candidate = _candidate(gate)
    gw = await gateway(candidate)
    try:
        transport = ASGITransport(app=gw.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/v1/chat/completions", json=_CHAT)
        assert response.status_code == 200, response.text
        await until(lambda: bool(candidate.calls))
        gw.runner.watch_once()
        assert gw.runner.running

        offer_experiments(monkeypatch, False)
        assert gw.runner.watching() is False
        gw.runner.watch_once()
        await gw.shadows_end()
    finally:
        gate.set()
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", "experiments_off")
    assert gw.runner._backoff.remaining(CANDIDATE) == 0


# -- the routes -------------------------------------------------------------------


@pytest.fixture
async def admin_client():
    """Admin's experiment routes, with every caller admitted as an administrator."""
    app = FastAPI()
    app.include_router(admin_experiments.router)
    app.dependency_overrides[deps.verify_admin_access] = lambda: "admin"
    app.dependency_overrides[deps.get_admin_audit_actor] = lambda: None
    app.dependency_overrides[deps.get_operational_store] = lambda: None
    app.dependency_overrides[deps.get_services] = lambda: None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


_ADMIN_ROUTES = [
    ("GET", "/admin/experiments", None),
    ("GET", "/admin/experiments/settings", None),
    ("PATCH", "/admin/experiments/settings", {"enabled": True}),
    ("GET", "/admin/experiments/cand", None),
    ("PUT", "/admin/experiments/cand", {}),
    ("POST", "/admin/experiments/cand/stop", None),
    ("DELETE", "/admin/experiments/cand", None),
    ("GET", "/admin/experiments/cand/summary", None),
    ("GET", "/admin/experiments/cand/pairs", None),
    ("GET", "/admin/experiments/cand/pair?shadow_request_id=r-1", None),
]


@pytest.mark.parametrize("on", [None, False])
@pytest.mark.parametrize(("method", "path", "body"), _ADMIN_ROUTES)
async def test_off_every_admin_experiment_route_answers_404(
    admin_client, monkeypatch, on, method, path, body
):
    offer_experiments(monkeypatch, on)
    response = await admin_client.request(method, path, json=body)
    assert response.status_code == 404
    assert response.json()["detail"] == DISABLED_DETAIL


async def test_on_the_admin_experiment_routes_are_reached(admin_client, monkeypatch):
    offer_experiments(monkeypatch)
    response = await admin_client.get("/admin/experiments")
    # Past the feature gate: this app has no database, which the route reports.
    assert response.status_code != 404
    assert response.json()["detail"] != DISABLED_DETAIL


@pytest.fixture
async def research_client():
    """A distribution's research API, mounted behind the gateway's checks."""
    routes = APIRouter()

    @routes.get("/experiments")
    async def listing() -> dict:
        return {"experiments": []}

    app = FastAPI()
    app.include_router(research.platform_router(routes))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.mark.parametrize("on", [None, False])
async def test_off_the_research_api_answers_404_before_any_credential(
    research_client, monkeypatch, on
):
    token = "research-platform-token-0123456789"
    monkeypatch.setenv(
        "RESEARCH_PLATFORM_CREDENTIALS",
        json.dumps(
            [
                {
                    "id": "p-1",
                    "sha256": hashlib.sha256(token.encode()).hexdigest(),
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            ]
        ),
    )
    offer_experiments(monkeypatch, on)
    for headers in ({}, {"Authorization": f"Bearer {token}"}):
        response = await research_client.get("/internal/research/experiments", headers=headers)
        assert response.status_code == 404
        assert response.json()["detail"] == DISABLED_DETAIL


async def test_on_the_research_api_still_needs_the_platform_credential(
    research_client, monkeypatch
):
    token = "research-platform-token-0123456789"
    offer_experiments(monkeypatch)
    # No credentials configured: past the feature gate, into require_research_platform's own 404.
    unconfigured = await research_client.get("/internal/research/experiments")
    assert unconfigured.status_code == 404
    assert unconfigured.json()["detail"]["error"]["type"] == "research_api_not_configured"

    monkeypatch.setenv(
        "RESEARCH_PLATFORM_CREDENTIALS",
        json.dumps(
            [
                {
                    "id": "p-1",
                    "sha256": hashlib.sha256(token.encode()).hexdigest(),
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            ]
        ),
    )
    missing = await research_client.get("/internal/research/experiments")
    assert missing.status_code == 401
    admitted = await research_client.get(
        "/internal/research/experiments", headers={"Authorization": f"Bearer {token}"}
    )
    assert admitted.status_code == 200
    assert admitted.json() == {"experiments": []}
