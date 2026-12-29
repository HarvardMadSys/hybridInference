"""``features.experiments``: experiments are opt-in, and off they copy nothing and answer 404.

A deployment that never set ``features.experiments: true`` must not run a
shadow, whatever the ``experiments_enabled`` kill switch and the stored
experiments say, and its experiment routes, Admin's and the research
platform's, must not exist for it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import math
import time
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from serving.config import app_config
from serving.config.distribution import (
    DistributionAccounting,
    DistributionDeployment,
    DistributionInfo,
    DistributionPaths,
    DistributionSite,
    get_distribution_config,
)
from serving.config.experiments import EXPERIMENTS_ENABLED_KEY, STALE_AFTER_SECONDS
from serving.config.runtime_settings import RuntimeSettings
from serving.experiments import (
    DISABLED_DETAIL,
    edge,
    feature_enabled,
    require_feature_enabled,
    runner as runner_module,
    site_config_stale,
)
from serving.servers import deps
from serving.servers.routers import anthropic_messages, research, site_config
from serving.servers.routers.admin import experiments as admin_experiments
from tests.fixtures.app_config_store import FakeAppConfigStore, row
from tests.fixtures.experiments import (
    CALLER,
    CANDIDATE,
    EXPERIMENT_ID,
    MODEL,
    FakeResponseStore,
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


# -- async races after switch turn-off --------------------------------------------


class _TrackedLease:
    """Fake target bundle lease recording bind/release lifecycle."""

    def __init__(self) -> None:
        self.released = 0
        self.bound_tasks: list[object] = []

    def bind_task(self, task: object, *, replace: bool = False) -> None:
        self.bound_tasks.append(task)

    def release(self) -> None:
        self.released += 1


async def test_review_switch_while_reading_setting(monkeypatch):
    offer_experiments(monkeypatch)
    started = asyncio.Event()
    proceed = asyncio.Event()

    class WaitingSettings(FakeSettings):
        async def get_bool(self, key):
            if key == "force_chat_completions_streaming" and not started.is_set():
                started.set()
                await proceed.wait()
            return await super().get_bool(key)

    candidate = _candidate()
    gw = await gateway(candidate, settings=WaitingSettings())
    try:
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            task = asyncio.create_task(client.post("/v1/chat/completions", json=_CHAT))
            await asyncio.wait_for(started.wait(), timeout=3)
            offer_experiments(monkeypatch, False)
            assert not gw.runner.watching()
            gw.runner.watch_once()
            assert not candidate.calls
            proceed.set()
            result = await asyncio.wait_for(task, timeout=3)
            assert result.status_code == 200
            await gw.shadows_end()
            assert not gw.runner.watching()
            assert len(candidate.calls) == 0
            assert gw.runner.status()["in_flight"] == 0
            assert gw.runner._usage.spent(EXPERIMENT_ID) == (Decimal(0), 0)
            assert not gw.runner.counts
    finally:
        proceed.set()
        await gw.close()
    assert gw.store.rows == []


@pytest.mark.parametrize("reroute_result", [False, True])
async def test_messages_may_reroute_small_call_race_drops_cleanly(monkeypatch, reroute_result):
    """Disabling experiments while awaiting ``may_reroute_small_call`` leaks no state."""
    offer_experiments(monkeypatch)
    started = asyncio.Event()
    proceed = asyncio.Event()
    leases_acquired: list[_TrackedLease] = []

    async def slow_reroute_enabled() -> bool:
        if not started.is_set():
            started.set()
            await proceed.wait()
        return reroute_result

    def track_lease(*_args, **_kwargs):
        lease = _TrackedLease()
        leases_acquired.append(lease)
        return True, lease

    monkeypatch.setattr(anthropic_messages, "_reroute_enabled", slow_reroute_enabled)
    monkeypatch.setattr(runner_module, "acquire_shadow_target_lease", track_lease)

    # A reasoning model with small max_tokens causes may_reroute_small_call to await _reroute_enabled.
    prod = Upstream(
        model_config("prod", supported_params=["temperature", "max_tokens", "thinking"]),
        text="A answer",
    )
    candidate = _candidate()
    gw = await gateway(candidate, prod=prod, user_ctx=CALLER)
    try:
        body = {"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "Hi"}]}
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            task = asyncio.create_task(client.post("/v1/messages", json=body))
            await asyncio.wait_for(started.wait(), timeout=3)
            offer_experiments(monkeypatch, False)
            assert not gw.runner.watching()
            proceed.set()
            response = await asyncio.wait_for(task, timeout=3)
        assert response.status_code == 200, response.text
        await gw.shadows_end()
        assert candidate.calls == []
        assert leases_acquired == []
        assert gw.runner.status()["in_flight"] == 0
        assert gw.runner._usage.spent(EXPERIMENT_ID) == (Decimal(0), 0)
        assert not gw.runner.counts
    finally:
        proceed.set()
        await gw.close()
    assert gw.store.rows == []


@pytest.mark.parametrize(
    ("trigger", "expected_reason"),
    [
        ("feature_off", "experiments_off"),
        ("kill_switch_off", "experiments_off"),
        ("stopped", "experiment_stopped"),
        ("stale", "config_stale"),
    ],
)
async def test_post_create_task_pre_replay_race_cancels_before_upstream(
    monkeypatch, trigger, expected_reason
):
    """If stopped after ``create_task`` but before ``_run`` replays, settle cleanly as cancelled."""
    offer_experiments(monkeypatch)
    leases: list[_TrackedLease] = []

    def track_lease(*_args, **_kwargs):
        lease = _TrackedLease()
        leases.append(lease)
        return True, lease

    monkeypatch.setattr(runner_module, "acquire_shadow_target_lease", track_lease)
    candidate = _candidate()
    gw = await gateway(candidate, user_ctx=CALLER)
    try:
        from starlette.datastructures import Headers

        from serving.experiments.edge import Capture
        from serving.surfaces.context import ClientOrigin
        from serving.utils.request_ip import ClientIpInfo

        ip = ClientIpInfo(
            client_ip="203.0.113.7",
            peer_ip="203.0.113.7",
            source="peer",
            trusted_proxy_headers=False,
            resolved=True,
        )
        capture = Capture(
            surface="chat",
            body=_CHAT,
            raw_body=json.dumps(_CHAT).encode(),
            origin=ClientOrigin(
                resolve_ip=lambda: ip,
                user_agent="pytest",
                referer=None,
                route_path="/v1/chat/completions",
                authorization_header=True,
                headers=Headers(),
            ),
            user_ctx=CALLER,
        )
        # capture() schedules the shadow task; it has not executed _run() yet.
        fork = await gw.runner.capture(capture)
        assert fork is not None
        assert len(gw.runner.running) == 1
        assert len(leases) == 1
        assert leases[0].released == 0

        # Flip the switch without calling watch_once(): _run() must self-cancel before replay().
        if trigger == "feature_off":
            offer_experiments(monkeypatch, False)
        elif trigger == "kill_switch_off":
            gw.runner._settings.values[EXPERIMENTS_ENABLED_KEY] = False
        elif trigger == "stopped":
            gw.runner._resolver.experiments[EXPERIMENT_ID] = dataclasses.replace(
                gw.runner._resolver.experiments[EXPERIMENT_ID], state="stopped"
            )
        else:
            gw.runner._resolver.is_ready = False

        await gw.shadows_end()
        assert candidate.calls == []
        assert gw.runner.status()["in_flight"] == 0
        assert leases[0].released == 1
        assert gw.runner.counts["shadowed"] == 1
        assert gw.runner.counts["shadow:cancelled"] == 1
        # DailyUsage counts the cancelled shadow row, matching _SPEND_SQL (shadow_status IS NOT NULL).
        assert gw.runner._usage.spent(EXPERIMENT_ID) == (Decimal(0), 1)
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", expected_reason)
    assert paired.shadow.started_after_ms is None
    assert gw.runner._backoff.remaining(CANDIDATE) == 0


@pytest.mark.parametrize("force_stream", [False, True])
async def test_mid_replay_chat_aborts_before_upstream_dispatch(monkeypatch, force_stream):
    """Disabling experiments during ``execute_chat``'s ``ChatOptions.online`` read skips upstream."""
    offer_experiments(monkeypatch)
    mid_replay_started = asyncio.Event()
    mid_replay_proceed = asyncio.Event()
    leases: list[_TrackedLease] = []

    def track_lease(*_args, **_kwargs):
        lease = _TrackedLease()
        leases.append(lease)
        return True, lease

    class MidReplaySettings(FakeSettings):
        def __init__(self) -> None:
            super().__init__()
            self.force_reads = 0

        async def get_bool(self, key: str) -> bool:
            if key == "force_chat_completions_streaming":
                self.force_reads += 1
                # Call 1 is runner._start() -> _request_needs(); call 2 is shadow execute_chat().
                if self.force_reads == 2:
                    mid_replay_started.set()
                    await mid_replay_proceed.wait()
                    return force_stream
                return force_stream
            return await super().get_bool(key)

    monkeypatch.setattr(runner_module, "acquire_shadow_target_lease", track_lease)
    candidate = _candidate()
    settings = MidReplaySettings()
    gw = await gateway(candidate, settings=settings, user_ctx=CALLER)
    try:
        from starlette.datastructures import Headers

        from serving.experiments.edge import Capture
        from serving.surfaces.context import ClientOrigin
        from serving.utils.request_ip import ClientIpInfo

        ip = ClientIpInfo(
            client_ip="203.0.113.7",
            peer_ip="203.0.113.7",
            source="peer",
            trusted_proxy_headers=False,
            resolved=True,
        )
        capture = Capture(
            surface="chat",
            body=_CHAT,
            raw_body=json.dumps(_CHAT).encode(),
            origin=ClientOrigin(
                resolve_ip=lambda: ip,
                user_agent="pytest",
                referer=None,
                route_path="/v1/chat/completions",
                authorization_header=True,
                headers=Headers(),
            ),
            user_ctx=CALLER,
        )
        fork = await gw.runner.capture(capture)
        assert fork is not None
        await asyncio.wait_for(mid_replay_started.wait(), timeout=3)
        # Switch off mid-replay without calling watch_once(): before_dispatch must abort cleanly.
        offer_experiments(monkeypatch, False)
        mid_replay_proceed.set()
        await gw.shadows_end()
        assert candidate.calls == []
        assert gw.runner.status()["in_flight"] == 0
        assert len(leases) == 1 and leases[0].released == 1
        assert gw.runner.counts["shadow:cancelled"] == 1
        assert gw.runner._usage.spent(EXPERIMENT_ID) == (Decimal(0), 1)
    finally:
        mid_replay_proceed.set()
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", "experiments_off")
    assert gw.runner._backoff.remaining(CANDIDATE) == 0


async def test_mid_replay_responses_aborts_after_response_store_read(monkeypatch):
    """Disabling experiments while ``execute_responses`` awaits ``response_store`` skips upstream."""
    offer_experiments(monkeypatch)
    read_started = asyncio.Event()
    read_proceed = asyncio.Event()
    leases: list[_TrackedLease] = []

    def track_lease(*_args, **_kwargs):
        lease = _TrackedLease()
        leases.append(lease)
        return True, lease

    class WaitingResponseStore(FakeResponseStore):
        async def get_conversation(self, response_id: str, *, user_id: str):
            read_started.set()
            await read_proceed.wait()
            return await super().get_conversation(response_id, user_id=user_id)

    monkeypatch.setattr(runner_module, "acquire_shadow_target_lease", track_lease)
    candidate = _candidate()
    history = [{"role": "user", "content": "Earlier"}]
    store = WaitingResponseStore({("resp_prev", CALLER["user_id"]): (history, len(history))})
    gw = await gateway(candidate, response_store=store, user_ctx=CALLER)
    try:
        from starlette.datastructures import Headers

        from serving.experiments.edge import Capture
        from serving.surfaces.context import ClientOrigin
        from serving.utils.request_ip import ClientIpInfo

        ip = ClientIpInfo(
            client_ip="203.0.113.7",
            peer_ip="203.0.113.7",
            source="peer",
            trusted_proxy_headers=False,
            resolved=True,
        )
        body = {"model": MODEL, "input": "Follow up", "previous_response_id": "resp_prev"}
        capture = Capture(
            surface="responses",
            body=body,
            raw_body=json.dumps(body).encode(),
            origin=ClientOrigin(
                resolve_ip=lambda: ip,
                user_agent="pytest",
                referer=None,
                route_path="/v1/responses",
                authorization_header=True,
                headers=Headers(),
            ),
            user_ctx=CALLER,
        )
        fork = await gw.runner.capture(capture)
        assert fork is not None
        await asyncio.wait_for(read_started.wait(), timeout=3)
        offer_experiments(monkeypatch, False)
        read_proceed.set()
        await gw.shadows_end()
        assert candidate.calls == []
        assert gw.runner.status()["in_flight"] == 0
        assert len(leases) == 1 and leases[0].released == 1
        assert gw.runner.counts["shadow:cancelled"] == 1
    finally:
        read_proceed.set()
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", "experiments_off")
    assert gw.runner._backoff.remaining(CANDIDATE) == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_mid_replay_messages_aborts_before_upstream_dispatch(monkeypatch, stream):
    """Disabling experiments while ``execute_messages`` suspends skips upstream via ``MessagesTarget``."""
    offer_experiments(monkeypatch)
    resolve_started = asyncio.Event()
    resolve_proceed = asyncio.Event()
    leases: list[_TrackedLease] = []

    def track_lease(*_args, **_kwargs):
        lease = _TrackedLease()
        leases.append(lease)
        return True, lease

    class WaitingVisibility:
        async def get_effective_required_role(
            self, model_id: str, baseline_role: str = "free"
        ) -> str:
            resolve_started.set()
            await resolve_proceed.wait()
            return baseline_role

    monkeypatch.setattr(runner_module, "acquire_shadow_target_lease", track_lease)
    candidate = _candidate()
    gw = await gateway(candidate, user_ctx=CALLER)
    # Inject a visibility resolver into live services so execute_messages suspends before dispatch.
    gw.runner._live = dataclasses.replace(gw.runner._live, visibility=WaitingVisibility())
    try:
        from starlette.datastructures import Headers

        from serving.experiments.edge import Capture
        from serving.surfaces.context import ClientOrigin
        from serving.utils.request_ip import ClientIpInfo

        ip = ClientIpInfo(
            client_ip="203.0.113.7",
            peer_ip="203.0.113.7",
            source="peer",
            trusted_proxy_headers=False,
            resolved=True,
        )
        body = {
            "model": MODEL,
            "max_tokens": 128,
            "stream": stream,
            "messages": [{"role": "user", "content": "Hi"}],
        }
        capture = Capture(
            surface="messages",
            body=body,
            raw_body=json.dumps(body).encode(),
            origin=ClientOrigin(
                resolve_ip=lambda: ip,
                user_agent="pytest",
                referer=None,
                route_path="/v1/messages",
                authorization_header=True,
                headers=Headers(),
            ),
            user_ctx=CALLER,
        )
        fork = await gw.runner.capture(capture)
        assert fork is not None
        await asyncio.wait_for(resolve_started.wait(), timeout=3)
        offer_experiments(monkeypatch, False)
        resolve_proceed.set()
        await gw.shadows_end()
        assert candidate.calls == []
        assert gw.runner.status()["in_flight"] == 0
        assert len(leases) == 1 and leases[0].released == 1
        assert gw.runner.counts["shadow:cancelled"] == 1
    finally:
        resolve_proceed.set()
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", "experiments_off")
    assert gw.runner._backoff.remaining(CANDIDATE) == 0


# -- multi-replica propagation & staleness fail-closed ----------------------------


def _site_doc(experiments: bool | None) -> str:
    features = {} if experiments is None else {"experiments": experiments}
    return json.dumps(
        {"schema_version": 1, "distribution": {"id": "replica-test"}, "features": features}
    )


async def test_multi_worker_site_configuration_refresh_propagates_turn_off():
    """Worker B learns ``features.experiments=false`` on ``app_config.refresh()`` and cancels shadows."""
    store = FakeAppConfigStore([row("SITE_CONFIGURATION", _site_doc(True))])
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    assert site_config_stale() is False
    assert feature_enabled() is True

    gate = asyncio.Event()
    candidate = _candidate(gate)
    gw = await gateway(candidate)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            first = await client.post("/v1/chat/completions", json=_CHAT)
        assert first.status_code == 200
        await until(lambda: bool(candidate.calls))
        assert len(candidate.calls) == 1

        # Another replica saves SITE_CONFIGURATION turning experiments off.
        await store.write([row("SITE_CONFIGURATION", _site_doc(False))])
        # Before this worker's refresh runs, cached state is still on.
        assert gw.runner.watching() is True

        # Refresh propagates the turn-off to this worker.
        await app_config.refresh()
        assert feature_enabled() is False
        assert gw.runner.watching() is False

        # New requests are no longer copied.
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            second = await client.post("/v1/chat/completions", json=_CHAT)
        assert second.status_code == 200
        assert len(candidate.calls) == 1

        # Watch loop cancels the in-flight shadow started before the refresh.
        gw.runner.watch_once()
        await gw.shadows_end()
    finally:
        gate.set()
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", "experiments_off")


async def test_site_config_refresh_failure_fails_closed_and_recovers():
    """Stale ``app_config`` fails closed with ``config_stale`` and recovers after refresh succeeds."""
    store = FakeAppConfigStore([row("SITE_CONFIGURATION", _site_doc(True))])
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    assert site_config_stale() is False
    assert feature_enabled() is True

    gate = asyncio.Event()
    candidate = _candidate(gate)
    gw = await gateway(candidate)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            first = await client.post("/v1/chat/completions", json=_CHAT)
        assert first.status_code == 200
        await until(lambda: bool(candidate.calls))

        # Database refresh begins failing and age passes STALE_AFTER_SECONDS.
        original_fetch_all = store.fetch_all

        async def broken_fetch_all(*, include_reset: bool = False):
            raise RuntimeError("database unreachable")

        store.fetch_all = broken_fetch_all  # type: ignore[method-assign]
        app_config._STATE.read_at = time.monotonic() - STALE_AFTER_SECONDS - 1.0
        with pytest.raises(RuntimeError, match="database unreachable"):
            await app_config.refresh()

        assert site_config_stale() is True
        assert feature_enabled() is False
        with pytest.raises(HTTPException) as refused:
            require_feature_enabled()
        assert refused.value.status_code == 404
        assert gw.runner.watching() is False
        assert gw.runner.status()["enabled"] is False

        # New requests are refused by the copy point while stale.
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            while_stale = await client.post("/v1/chat/completions", json=_CHAT)
        assert while_stale.status_code == 200
        assert len(candidate.calls) == 1

        # Watch loop cancels in-flight shadows with config_stale (before checking _enabled()).
        gw.runner.watch_once()
        await gw.shadows_end()

        # Once DB recovers and refresh succeeds, experiments recover cleanly.
        store.fetch_all = original_fetch_all  # type: ignore[method-assign]
        await app_config.refresh()
        assert site_config_stale() is False
        assert feature_enabled() is True
        assert gw.runner.watching() is True

        gate.set()
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            recovered = await client.post("/v1/chat/completions", json=_CHAT)
        assert recovered.status_code == 200
        await until(lambda: len(candidate.calls) == 2)
        await gw.shadows_end()
    finally:
        gate.set()
        await gw.close()
    outcomes = sorted(
        (r.shadow.status, r.shadow.error_class)
        for r in gw.store.merged().values()
        if r.shadow is not None
    )
    assert outcomes == [("cancelled", "config_stale"), ("ok", None)]


def test_attached_unread_app_config_store_is_stale():
    """``seconds_since_read() == math.inf`` (store attached, never read) fails closed."""
    store = FakeAppConfigStore([row("SITE_CONFIGURATION", _site_doc(True))])
    app_config._STATE.store = store
    app_config._STATE.read_at = None
    assert app_config.seconds_since_read() == math.inf
    assert site_config_stale() is True
    assert feature_enabled() is False


async def test_runtime_settings_refresh_failure_fails_closed_and_recovers(monkeypatch):
    """Stale ``RuntimeSettings`` fails closed with ``config_stale`` and recovers after refresh."""
    offer_experiments(monkeypatch)

    op_store = MagicMock()
    op_store.list_settings = AsyncMock(
        return_value=[{"key": EXPERIMENTS_ENABLED_KEY, "value": "True", "value_type": "bool"}]
    )
    op_store.get_setting = AsyncMock(return_value=None)
    settings = RuntimeSettings(op_store)
    await settings.refresh()
    age = settings.seconds_since_refresh()
    assert age is not None and age < 5.0

    gate = asyncio.Event()
    candidate = _candidate(gate)
    gw = await gateway(candidate, settings=settings)
    try:
        assert gw.runner.watching() is True
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            first = await client.post("/v1/chat/completions", json=_CHAT)
        assert first.status_code == 200
        await until(lambda: bool(candidate.calls))

        # Refresh fails and last successful refresh ages past STALE_AFTER_SECONDS.
        op_store.list_settings = AsyncMock(side_effect=RuntimeError("db down"))
        settings._last_refresh_at = time.monotonic() - STALE_AFTER_SECONDS - 1.0
        with pytest.raises(RuntimeError, match="db down"):
            await settings.refresh()

        stale_age = settings.seconds_since_refresh()
        assert stale_age is not None and stale_age > STALE_AFTER_SECONDS
        assert gw.runner._settings_stale() is True
        assert gw.runner._config_stale() is True
        assert gw.runner.watching() is False
        assert gw.runner.status()["enabled"] is False

        # New requests are not copied while stale.
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            while_stale = await client.post("/v1/chat/completions", json=_CHAT)
        assert while_stale.status_code == 200
        assert len(candidate.calls) == 1

        # Watch loop cancels in-flight shadows with config_stale.
        gw.runner.watch_once()
        await gw.shadows_end()

        # Recovery: list_settings succeeds again.
        op_store.list_settings = AsyncMock(
            return_value=[{"key": EXPERIMENTS_ENABLED_KEY, "value": "True", "value_type": "bool"}]
        )
        await settings.refresh()
        recovered_age = settings.seconds_since_refresh()
        assert recovered_age is not None and recovered_age < 5.0
        assert gw.runner._settings_stale() is False
        assert gw.runner.watching() is True

        gate.set()
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            recovered = await client.post("/v1/chat/completions", json=_CHAT)
        assert recovered.status_code == 200
        await until(lambda: len(candidate.calls) == 2)
        await gw.shadows_end()
    finally:
        gate.set()
        await gw.close()
    outcomes = sorted(
        (r.shadow.status, r.shadow.error_class)
        for r in gw.store.merged().values()
        if r.shadow is not None
    )
    assert outcomes == [("cancelled", "config_stale"), ("ok", None)]


# -- rolling upgrade & rollback schema compatibility ------------------------------


class _LegacyDistributionFeatures(BaseModel):
    """Pre-flag ``DistributionFeatures`` schema (``extra='forbid'``, no ``experiments`` field)."""

    model_config = ConfigDict(extra="forbid")

    routers: list[str] = Field(default_factory=list)
    public_signup: bool | None = None
    rag: bool | None = None
    rag_public: bool | None = None
    public_stats: bool | None = None
    openinfra: bool | None = None
    organizations: bool | None = None


class _LegacyDistributionConfig(BaseModel):
    """Pre-flag ``DistributionConfig`` schema modeling an un-upgraded backend replica."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(ge=1, le=1)
    distribution: DistributionInfo
    site: DistributionSite = Field(default_factory=DistributionSite)
    features: _LegacyDistributionFeatures = Field(default_factory=_LegacyDistributionFeatures)
    paths: DistributionPaths = Field(default_factory=DistributionPaths)
    deployment: DistributionDeployment = Field(default_factory=DistributionDeployment)
    accounting: DistributionAccounting = Field(default_factory=DistributionAccounting)


class _LegacySiteConfigFeatures(BaseModel):
    """Strict pre-flag ``/site-config`` ``features`` parser modeling an un-upgraded console."""

    model_config = ConfigDict(extra="forbid")

    routers: list[str]
    public_signup: bool | None
    phone_auth: bool = False
    rag: bool | None
    public_stats: bool | None = None
    openinfra: bool | None = None
    rag_public: bool | None = None
    research_consent: bool | None = None
    organizations: bool | None = None


def test_legacy_distribution_features_accepts_omitted_experiments_and_rejects_explicit_values():
    """Rolling upgrade/rollback contract: omitted key is accepted; explicit true or false fails."""
    default_off = {
        "schema_version": 1,
        "distribution": {"id": "deploy"},
        "features": {"public_signup": False, "rag": False},
    }
    parsed = _LegacyDistributionConfig.model_validate(default_off)
    assert parsed.distribution.id == "deploy"

    for explicit in (True, False):
        doc = {
            "schema_version": 1,
            "distribution": {"id": "deploy"},
            "features": {"public_signup": False, "experiments": explicit},
        }
        with pytest.raises(ValidationError) as exc_info:
            _LegacyDistributionConfig.model_validate(doc)
        assert any(err["type"] == "extra_forbidden" for err in exc_info.value.errors())


@pytest.mark.parametrize(("experiments", "accepted"), [(None, True), (False, True), (True, False)])
async def test_legacy_site_config_parser_accepts_default_off_and_rejects_enabled(
    monkeypatch, experiments, accepted
):
    """Pre-flag consoles accept ``/site-config`` while experiments are off and reject ``true``."""
    offer_experiments(monkeypatch, experiments)
    app = FastAPI()
    app.include_router(site_config.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/site-config")
    assert response.status_code == 200
    features = response.json()["features"]
    if accepted:
        assert "experiments" not in features
        _LegacySiteConfigFeatures.model_validate(features)
    else:
        assert features["experiments"] is True
        with pytest.raises(ValidationError) as exc_info:
            _LegacySiteConfigFeatures.model_validate(features)
        assert any(err["type"] == "extra_forbidden" for err in exc_info.value.errors())
