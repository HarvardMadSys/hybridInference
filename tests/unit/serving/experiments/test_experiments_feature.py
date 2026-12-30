"""``features.experiments``: experiments are opt-in, and off they copy nothing and answer 404.

A deployment that never opted in must not run a
shadow, whatever the ``experiments_enabled`` kill switch and the stored
experiments say, and its experiment routes, Admin's and the research
platform's, must not exist for it.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import gc
import hashlib
import json
import math
import time
import weakref
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from routing.routers import FixedRouter
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from serving.audit import AuditActor
from serving.config import app_config
from serving.config.distribution import (
    DistributionAccounting,
    DistributionDeployment,
    DistributionInfo,
    DistributionPaths,
    DistributionSite,
    get_distribution_config,
)
from serving.config.experiments import (
    EXPERIMENTS_ENABLED_KEY,
    STALE_AFTER_SECONDS,
    encode_experiment,
    setting_key,
)
from serving.config.runtime_settings import RuntimeSettings, get_runtime_settings
from serving.experiments import (
    DISABLED_DETAIL,
    edge,
    feature_enabled,
    require_feature_enabled,
    runner as runner_module,
    site_config_stale,
    site_config_valid,
    worker_quiesced_for_rollback,
)
from serving.experiments.research_policy import is_research_id
from serving.schemas_admin import ExperimentWorkerStatus
from serving.servers import deps, restart
from serving.servers.routers import (
    completions_stream,
    experiment_control,
    research,
    site_config,
)
from serving.servers.routers.admin import experiments as admin_experiments
from serving.surfaces.messages import preparation as messages_preparation
from serving.utils import context as req_ctx
from tests.fixtures import experiments as experiments_fixtures
from tests.fixtures.app_config_store import FakeAppConfigStore, row
from tests.fixtures.experiments import (
    CALLER,
    CANDIDATE,
    EXPERIMENT_ID,
    MODEL,
    FakeResponseStore,
    FakeSettings,
    Gateway,
    Upstream,
    engine_variant,
    gateway,
    model_config,
    offer_experiments,
    running_experiment,
    until,
)

_CHAT = {"model": MODEL, "messages": [{"role": "user", "content": "Hi"}]}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("HI_EXPERIMENTS_DEFAULT_ON", raising=False)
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

    monkeypatch.setattr(messages_preparation, "_reroute_enabled", slow_reroute_enabled)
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


async def test_mid_replay_chat_stream_turned_off_after_routing_header_skips_upstream(monkeypatch):
    """Turning off after ``_route_stream`` emits ``_routing`` aborts before hitting upstream."""
    offer_experiments(monkeypatch)
    header_seen = asyncio.Event()
    proceed = asyncio.Event()
    leases: list[_TrackedLease] = []

    def track_lease(*_args, **_kwargs):
        lease = _TrackedLease()
        leases.append(lease)
        return True, lease

    original_pump_stream = completions_stream.pump_stream

    async def pausing_pump_stream(source, queue, *, end):
        if not req_ctx.get().get(req_ctx.SHADOW_RUN):
            await original_pump_stream(source, queue, end=end)
            return

        async def _pause_after_routing():
            it = aiter(source)
            try:
                first = await anext(it)
                assert isinstance(first, dict) and "_routing" in first and not first.get("choices")
                yield first
                header_seen.set()
                await proceed.wait()
                async for item in it:
                    yield item
            finally:
                close = getattr(it, "aclose", None)
                if callable(close):
                    await close()

        await original_pump_stream(_pause_after_routing(), queue, end=end)

    monkeypatch.setattr(runner_module, "acquire_shadow_target_lease", track_lease)
    monkeypatch.setattr(completions_stream, "pump_stream", pausing_pump_stream)

    candidate = _candidate()
    gw = await gateway(candidate, user_ctx=CALLER)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=gw.app), base_url="http://test"
        ) as client:
            response = await client.post("/v1/chat/completions", json={**_CHAT, "stream": True})
        assert response.status_code == 200, response.text
        await asyncio.wait_for(header_seen.wait(), timeout=3)
        assert candidate.calls == []
        # Turn off experiments without calling watch_once(): post-header guard must abort.
        offer_experiments(monkeypatch, False)
        proceed.set()
        await gw.shadows_end()
        assert len(candidate.calls) == 0
        assert gw.runner.status()["in_flight"] == 0
        assert gw.runner.handoff_report()["running"] == 0
        assert len(leases) == 1 and leases[0].released == 1
        assert gw.runner.counts["shadow:cancelled"] == 1
    finally:
        proceed.set()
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


# -- cross-version rollback safety ------------------------------------------------


class _PreFlagExperimentRunner(runner_module.ExperimentRunner):
    """Pre-flag ``ExperimentRunner`` (``6ae35063f``): gates solely on ``experiments_enabled``."""

    def _enabled(self) -> bool:
        get_cached = getattr(self._settings, "get_cached", None)
        if not callable(get_cached):
            return False
        found, value = get_cached(EXPERIMENTS_ENABLED_KEY)
        return bool(found) and value is True

    def _config_stale(self) -> bool:
        return False


async def _pre_flag_gateway(
    monkeypatch: pytest.MonkeyPatch,
    candidate: Upstream,
    *,
    settings: Any,
    raw_site_config: str,
    experiments: tuple[Any, ...] | None = None,
) -> Gateway:
    """Build a real ASGI gateway modeling a pre-flag worker (``6ae35063f``)."""
    _LegacyDistributionConfig.model_validate(json.loads(raw_site_config))
    with monkeypatch.context() as m:
        m.setattr(experiments_fixtures, "ExperimentRunner", _PreFlagExperimentRunner)
        return await gateway(candidate, settings=settings, experiments=experiments)


def _settings_op_store(rows: dict[str, dict[str, Any]]) -> MagicMock:
    """In-memory ``site_settings`` store backing multi-replica ``RuntimeSettings`` and Admin API."""
    store = MagicMock()

    async def list_settings() -> list[dict[str, Any]]:
        return [dict(rows[key]) for key in sorted(rows)]

    async def get_setting(key: str) -> dict[str, Any] | None:
        item = rows.get(key)
        return dict(item) if item is not None else None

    async def compare_and_set_setting(
        key: str, expected: str | None, value: str, value_type: str, updated_by: str | None
    ) -> bool:
        current = rows.get(key)
        if (current["value"] if current is not None else None) != expected:
            return False
        rows[key] = {
            "key": key,
            "value": value,
            "value_type": value_type,
            "updated_at": datetime.now(UTC),
            "updated_by": updated_by,
        }
        return True

    store.list_settings = AsyncMock(side_effect=list_settings)
    store.get_setting = AsyncMock(side_effect=get_setting)
    store.compare_and_set_setting = AsyncMock(side_effect=compare_and_set_setting)
    store.list_model_visibility_overrides = AsyncMock(return_value=[])
    store.log_admin_action = AsyncMock()
    return store


@pytest.mark.parametrize("kill_switch", [True, False])
async def test_rollback_removing_feature_key_first_blocks_admin_and_exposes_preflag_worker(
    monkeypatch, kill_switch
):
    """Removing ``features.experiments`` first returns 404 on Admin API while pre-flag workers read ``experiments_enabled``."""
    raw_site_config = json.dumps(
        {"schema_version": 1, "distribution": {"id": "review"}, "features": {}}
    )
    monkeypatch.setenv("SITE_CONFIGURATION", raw_site_config)
    get_distribution_config.cache_clear()
    get_distribution_config()

    # On the new version, removing features.experiments first hides /admin/experiments/settings (404),
    # blocking administrators from turning experiments_enabled off without re-enabling the feature.
    admin_app = FastAPI()
    admin_app.include_router(admin_experiments.router)
    admin_app.dependency_overrides[deps.verify_admin_access] = lambda: "admin"
    admin_app.dependency_overrides[deps.get_admin_audit_actor] = lambda: None
    admin_app.dependency_overrides[deps.get_operational_store] = lambda: None
    admin_app.dependency_overrides[deps.get_services] = lambda: None
    async with AsyncClient(
        transport=ASGITransport(app=admin_app), base_url="http://test"
    ) as admin_client:
        r_get = await admin_client.get("/admin/experiments/settings")
        r_patch = await admin_client.patch("/admin/experiments/settings", json={"enabled": False})
    assert (r_get.status_code, r_get.json()["detail"]) == (404, DISABLED_DETAIL)
    assert (r_patch.status_code, r_patch.json()["detail"]) == (404, DISABLED_DETAIL)

    # New worker copies nothing with features.experiments removed regardless of kill_switch.
    new_candidate = _candidate()
    gw_new = await gateway(
        new_candidate, settings=FakeSettings(**{EXPERIMENTS_ENABLED_KEY: kill_switch})
    )
    try:
        assert gw_new.runner.watching() is False
        async with AsyncClient(
            transport=ASGITransport(app=gw_new.app), base_url="http://test"
        ) as client:
            r_new = await client.post("/v1/chat/completions", json=_CHAT)
        assert r_new.status_code == 200, r_new.text
        await gw_new.shadows_end()
    finally:
        await gw_new.close()
    assert len(new_candidate.calls) == 0

    # Pre-flag worker validates features: {} cleanly and gates solely on experiments_enabled:
    # leaving experiments_enabled=True resumes shadowing (1 call); turning it off first produces 0.
    old_candidate = _candidate()
    gw_old = await _pre_flag_gateway(
        monkeypatch,
        old_candidate,
        settings=FakeSettings(**{EXPERIMENTS_ENABLED_KEY: kill_switch}),
        raw_site_config=raw_site_config,
    )
    try:
        assert gw_old.runner.watching() is kill_switch
        async with AsyncClient(
            transport=ASGITransport(app=gw_old.app), base_url="http://test"
        ) as client:
            r_old = await client.post("/v1/chat/completions", json=_CHAT)
        assert r_old.status_code == 200, r_old.text
        if gw_old.runner.watching():
            await until(lambda: bool(old_candidate.calls))
        await gw_old.shadows_end()
    finally:
        await gw_old.close()
    assert len(old_candidate.calls) == (1 if kill_switch else 0)


@pytest.mark.parametrize(
    ("switch", "state"), [(True, "running"), (False, "running"), (True, "stopped")]
)
async def test_preserve_experiments_across_a_rolling_upgrade(monkeypatch, switch, state):
    """Old, new, and rolled-back workers must agree without migrating shared rows."""
    site = _site_doc(None)
    config_store = FakeAppConfigStore([row("SITE_CONFIGURATION", site)])
    await app_config.load(config_store, bootstrap=False)
    app_config.attach(config_store)
    monkeypatch.setenv("HI_EXPERIMENTS_DEFAULT_ON", "1")
    exp = running_experiment(variant=engine_variant(route_id=CANDIDATE), state=state)
    store = _review_store(exp)
    if not switch:
        assert await store.compare_and_set_setting(
            EXPERIMENTS_ENABLED_KEY, "True", "False", "bool", "admin-1"
        )
    original = await store.list_settings()
    public = await site_config.get_site_config()
    assert public["experiments_policy"] == {"default_on": True, "enabled": True}
    _LegacySiteConfigFeatures.model_validate(public["features"])
    assert "experiments" not in public["features"]
    for legacy in (True, False, True):
        rt = RuntimeSettings(store)
        await rt.refresh()
        candidate = _candidate()
        if legacy:
            gw = await _pre_flag_gateway(
                monkeypatch, candidate, settings=rt, experiments=(exp,), raw_site_config=site
            )
        else:
            gw = await gateway(candidate, settings=rt, experiments=(exp,))
        try:
            if not legacy:
                async with _review_admin(gw, store, rt) as admin:
                    settings = await admin.get("/admin/experiments/settings")
                    assert settings.status_code == 200
                    assert settings.json()["enabled"] is switch
            async with AsyncClient(
                transport=ASGITransport(app=gw.app), base_url="http://test"
            ) as client:
                assert (await client.post("/v1/chat/completions", json=_CHAT)).status_code == 200
            if switch and state == "running":
                await until(lambda upstream=candidate: bool(upstream.calls))
            await gw.shadows_end()
        finally:
            await gw.close()
        assert len(candidate.calls) == int(switch and state == "running")
        assert await store.list_settings() == original
    assert config_store.rows["SITE_CONFIGURATION"].value == site


@pytest.mark.parametrize("value", ["0", "true", "", "invalid"])
def test_deployment_opt_in_requires_literal_one(monkeypatch, value):
    monkeypatch.setenv("HI_EXPERIMENTS_DEFAULT_ON", value)
    offer_experiments(monkeypatch, None)
    assert not feature_enabled()


async def test_deployment_opt_in_respects_site_shutdown_and_staleness(monkeypatch):
    monkeypatch.setenv("HI_EXPERIMENTS_DEFAULT_ON", "1")
    assert not feature_enabled()
    store = FakeAppConfigStore([row("SITE_CONFIGURATION", _site_doc(False))])
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    assert not feature_enabled()
    await store.write([row("SITE_CONFIGURATION", _site_doc(None))])
    await app_config.refresh()
    assert feature_enabled()
    with monkeypatch.context() as m:
        m.setattr(app_config, "seconds_since_read", lambda: STALE_AFTER_SECONDS + 1)
        assert not feature_enabled()
    await store.write([row("SITE_CONFIGURATION", "{invalid")])
    await app_config.refresh()
    assert not feature_enabled()


async def test_safe_multi_replica_rollback_produces_zero_shadow_calls_on_new_and_preflag_workers(
    monkeypatch,
):
    """Following the 4-step rollback order produces 0 shadow calls on both new and pre-flag replicas."""
    config_store = FakeAppConfigStore([row("SITE_CONFIGURATION", _site_doc(True))])
    await app_config.load(config_store, bootstrap=False)
    app_config.attach(config_store)
    assert feature_enabled() is True

    stored_experiment = running_experiment(variant=engine_variant(route_id=CANDIDATE))
    settings_rows: dict[str, dict[str, Any]] = {
        EXPERIMENTS_ENABLED_KEY: {
            "key": EXPERIMENTS_ENABLED_KEY,
            "value": "True",
            "value_type": "bool",
            "updated_at": datetime.now(UTC),
            "updated_by": "admin-1",
        },
        setting_key(EXPERIMENT_ID): {
            "key": setting_key(EXPERIMENT_ID),
            "value": encode_experiment(stored_experiment),
            "value_type": "json",
            "updated_at": datetime.now(UTC),
            "updated_by": "admin-1",
        },
    }
    op_store = _settings_op_store(settings_rows)
    rt_a = RuntimeSettings(op_store)
    rt_b = RuntimeSettings(op_store)
    await rt_a.refresh()
    await rt_b.refresh()

    gate = asyncio.Event()
    cand_a = _candidate(gate)
    cand_b = _candidate(gate)
    gw_a = await gateway(cand_a, experiments=(stored_experiment,), settings=rt_a)
    gw_b = await gateway(cand_b, experiments=(stored_experiment,), settings=rt_b)
    gw_a.services.experiment_resolver = gw_a.runner._resolver
    gw_a.services.experiment_store = gw_a.store
    gw_old: Gateway | None = None

    admin_app = FastAPI()
    admin_app.include_router(admin_experiments.router)
    admin_app.include_router(site_config.router)
    admin_app.dependency_overrides[deps.verify_admin_access] = lambda: "admin-1"
    admin_app.dependency_overrides[deps.get_admin_audit_actor] = lambda: AuditActor(
        type="admin", id="admin-1"
    )
    admin_app.dependency_overrides[deps.get_operational_store] = lambda: op_store
    admin_app.dependency_overrides[deps.get_services] = lambda: gw_a.services
    admin_app.dependency_overrides[get_runtime_settings] = lambda: rt_a

    try:
        # Active shadows start in flight on both new-version replicas.
        async with (
            AsyncClient(transport=ASGITransport(app=gw_a.app), base_url="http://test") as client_a,
            AsyncClient(transport=ASGITransport(app=gw_b.app), base_url="http://test") as client_b,
            AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as admin,
        ):
            r1 = await client_a.post("/v1/chat/completions", json=_CHAT)
            r2 = await client_b.post("/v1/chat/completions", json=_CHAT)
            assert r1.status_code == 200 and r2.status_code == 200
            await until(lambda: len(cand_a.calls) == 1 and len(cand_b.calls) == 1)
            assert gw_a.runner.handoff_report()["running"] == 1
            assert gw_b.runner.handoff_report()["running"] == 1

            # Step 1: While features.experiments=True, turn experiments_enabled off via Admin API.
            patch_resp = await admin.patch("/admin/experiments/settings", json={"enabled": False})
            assert patch_resp.status_code == 200, patch_resp.text
            assert patch_resp.json()["enabled"] is False
            assert rt_a.get_cached(EXPERIMENTS_ENABLED_KEY) == (True, False)
            # Replica B has not refreshed yet.
            assert rt_b.get_cached(EXPERIMENTS_ENABLED_KEY) == (True, True)

            # Step 2: Refresh RuntimeSettings across replicas, run watch_once(), and drain shadows.
            await rt_a.refresh()
            await rt_b.refresh()
            assert gw_a.runner.watching() is False
            assert gw_b.runner.watching() is False
            gw_a.runner.watch_once()
            gw_b.runner.watch_once()
            await gw_a.shadows_end()
            await gw_b.shadows_end()
            assert gw_a.runner.handoff_report()["running"] == 0
            assert gw_b.runner.handoff_report()["running"] == 0

            listing = await admin.get("/admin/experiments")
            assert listing.status_code == 200, listing.text
            listing_body = listing.json()
            assert listing_body["settings"]["enabled"] is False
            assert [exp["active"] for exp in listing_body["experiments"]] == [False]
            assert listing_body["experiments"][0]["inactive_reason"] == "experiments_disabled"
            assert worker_quiesced_for_rollback(listing_body["worker"]) is True
            assert worker_quiesced_for_rollback(gw_a.runner.handoff_report()) is True
            assert worker_quiesced_for_rollback(gw_b.runner.handoff_report()) is True

            # New traffic on both new replicas produces 0 additional shadow calls.
            r3 = await client_a.post("/v1/chat/completions", json=_CHAT)
            r4 = await client_b.post("/v1/chat/completions", json=_CHAT)
            assert r3.status_code == 200 and r4.status_code == 200
            assert len(cand_a.calls) == 1 and len(cand_b.calls) == 1

            # Step 3: Remove features.experiments completely from SITE_CONFIGURATION and refresh.
            omitted_doc = _site_doc(None)
            await config_store.write([row("SITE_CONFIGURATION", omitted_doc)])
            await app_config.refresh()
            assert feature_enabled() is False
            _LegacyDistributionConfig.model_validate(json.loads(omitted_doc))

            sc = await admin.get("/site-config")
            assert sc.status_code == 200, sc.text
            assert "experiments" not in sc.json()["features"]
            _LegacySiteConfigFeatures.model_validate(sc.json()["features"])

            # Admin experiments routes now answer 404, and new traffic still copies nothing.
            assert (await admin.get("/admin/experiments/settings")).status_code == 404
            r5 = await client_a.post("/v1/chat/completions", json=_CHAT)
            r6 = await client_b.post("/v1/chat/completions", json=_CHAT)
            assert r5.status_code == 200 and r6.status_code == 200
            assert len(cand_a.calls) == 1 and len(cand_b.calls) == 1

        # Step 4: Roll back a replica to a pre-flag worker against features: {} and
        # experiments_enabled=False with the stored state="running" experiment still present.
        rt_old = RuntimeSettings(op_store)
        await rt_old.refresh()
        assert rt_old.get_cached(EXPERIMENTS_ENABLED_KEY) == (True, False)
        cand_old = _candidate()
        gw_old = await _pre_flag_gateway(
            monkeypatch,
            cand_old,
            settings=rt_old,
            raw_site_config=omitted_doc,
            experiments=(stored_experiment,),
        )
        assert gw_old.runner.watching() is False
        async with AsyncClient(
            transport=ASGITransport(app=gw_old.app), base_url="http://test"
        ) as client_old:
            r_old = await client_old.post("/v1/chat/completions", json=_CHAT)
        assert r_old.status_code == 200, r_old.text
        await gw_old.shadows_end()
        assert len(cand_old.calls) == 0
    finally:
        gate.set()
        if gw_old is not None:
            await gw_old.close()
        await gw_b.close()
        await gw_a.close()

    for gw_new in (gw_a, gw_b):
        [paired] = gw_new.store.merged().values()
        assert (paired.shadow.status, paired.shadow.error_class) == (
            "cancelled",
            "experiments_off",
        )


# -- router fallback switch guards & per-replica rollback status ------------------


def _review_store(*experiments):
    row_data = {
        "key": EXPERIMENTS_ENABLED_KEY,
        "value": "True",
        "value_type": "bool",
        "updated_at": datetime.now(UTC),
        "updated_by": "admin-1",
    }
    rows = {EXPERIMENTS_ENABLED_KEY: row_data}
    for experiment in experiments:
        key = setting_key(experiment.experiment_id)
        rows[key] = {
            **row_data,
            "key": key,
            "value": encode_experiment(experiment),
            "value_type": "json",
        }
    return _settings_op_store(rows)


def _review_admin(gw, store, rt):
    gw.services.experiment_resolver = gw.runner._resolver
    gw.services.experiment_store = gw.store
    app = FastAPI()
    app.include_router(admin_experiments.router)
    app.dependency_overrides[deps.verify_admin_access] = lambda: "admin-1"
    app.dependency_overrides[deps.get_admin_audit_actor] = lambda: AuditActor(
        type="admin", id="admin-1"
    )
    app.dependency_overrides[deps.get_operational_store] = lambda: store
    app.dependency_overrides[deps.get_services] = lambda: gw.services
    app.dependency_overrides[get_runtime_settings] = lambda: rt
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("switch", ["unchanged", "site", "runtime"])
async def test_review_switch_off_before_router_fallback(stream, switch):
    """Switching off mid-attempt stops FixedRouter fallback before calling the backup endpoint."""
    config_store = FakeAppConfigStore([row("SITE_CONFIGURATION", _site_doc(True))])
    await app_config.load(config_store, bootstrap=False)
    app_config.attach(config_store)
    primary_started = asyncio.Event()
    fail_primary = asyncio.Event()
    attempts: list[tuple[str, bool]] = []

    class Candidate(Upstream):
        async def _wait(self, messages, params):
            attempts.append((self.config.endpoint_id, gw.runner.watching()))
            if len(attempts) == 1:
                primary_started.set()
                await fail_primary.wait()
                raise ConnectionError("primary failed before first token")
            await super()._wait(messages, params)

    targets = [Candidate(model_config(name, model="lab"), text="B") for name in ("one", "two")]
    variant = engine_variant(mode="router", model="lab", route_id=None)
    exp = running_experiment(variant=variant)
    store = _review_store(exp)
    rt = RuntimeSettings(store)
    await rt.refresh()
    gw = await gateway(
        experiments=(exp,),
        extra_routes={"lab": [(target, 1.0) for target in targets]},
        roles={"lab": "admin"},
        user_ctx=CALLER,
        settings=rt,
    )
    recorded_failures: list[str] = []
    orig_record_failure = gw.router.endpoint_health_registry.record_failure

    def _spy_record_failure(endpoint_id: str, *args: Any, **kwargs: Any) -> Any:
        recorded_failures.append(endpoint_id)
        return orig_record_failure(endpoint_id, *args, **kwargs)

    gw.router.endpoint_health_registry.record_failure = _spy_record_failure  # type: ignore[method-assign]

    recorded_observations: list[Any] = []
    orig_record_observation = gw.router.record_observation

    def _spy_record_observation(obs: Any) -> None:
        recorded_observations.append(obs)
        orig_record_observation(obs)

    gw.router.record_observation = _spy_record_observation  # type: ignore[method-assign]

    try:
        response = await gw.post(body={"stream": stream})
        assert response.status_code == 200
        await asyncio.wait_for(primary_started.wait(), timeout=3)
        if switch == "site":
            await config_store.write([row("SITE_CONFIGURATION", _site_doc(None))])
            await app_config.refresh()
            assert not feature_enabled()
        elif switch == "runtime":
            async with _review_admin(gw, store, rt) as admin:
                off = await admin.patch("/admin/experiments/settings", json={"enabled": False})
                assert off.status_code == 200 and not off.json()["enabled"]
        assert gw.runner.watching() == (switch == "unchanged")
        fail_primary.set()
        await gw.shadows_end()
        assert gw.runner.status()["in_flight"] == 0
        assert gw.runner.handoff_report()["running"] == 0
    finally:
        fail_primary.set()
        await gw.close()

    [paired] = gw.store.merged().values()
    print("STREAM", stream, "SWITCH", switch, "ATTEMPTS", attempts, "RESULT", paired.shadow.status)
    assert len(gw.prod.calls) == 1
    primary_ep = attempts[0][0]
    backup_ep = "lab:two" if primary_ep == "lab:one" else "lab:one"
    if switch == "unchanged":
        assert len(attempts) == 2 and paired.shadow.status == "ok"
    else:
        assert len(attempts) == 1, attempts
        assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", "experiments_off")
        assert backup_ep not in recorded_failures
        backup_snap = gw.router.endpoint_health_registry.snapshot().get(backup_ep)
        if backup_snap is not None:
            assert backup_snap["availability"] == 1.0
            assert backup_snap["circuit_state"] == "closed"
            assert backup_snap["last_error_status"] is None
            assert backup_snap["consecutive_auth_rejections"] == 0
        lab_observations = [obs for obs in recorded_observations if obs.model_id == "lab"]
        assert lab_observations == []


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("switch", ["unchanged", "site", "runtime"])
async def test_routewise_router_fallback_aborts_when_switch_turns_off(stream, switch):
    """RouteWiseRouter fallback aborts via LeafBackend when experiments turn off mid-attempt."""
    config_store = FakeAppConfigStore([row("SITE_CONFIGURATION", _site_doc(True))])
    await app_config.load(config_store, bootstrap=False)
    app_config.attach(config_store)
    primary_started = asyncio.Event()
    fail_primary = asyncio.Event()
    attempts: list[tuple[str, bool]] = []

    class Candidate(Upstream):
        async def _wait(self, messages, params):
            attempts.append((self.config.endpoint_id, gw.runner.watching()))
            if len(attempts) == 1:
                primary_started.set()
                await fail_primary.wait()
                raise ConnectionError("routewise primary failed before first token")
            await super()._wait(messages, params)

    targets = [
        Candidate(model_config(name, model="lab"), text="B") for name in ("rw-one", "rw-two")
    ]
    shared_router = FixedRouter()
    shared_router.register_route("lab", [(t, 1.0) for t in targets], required_role="admin")
    rw_router = RouteWiseRouter(
        shared_router,
        config=RouteWiseConfig(
            fallback_mode="policy",
            routewise_probe_enabled=False,
            random_seed=0,
        ),
    )

    class _Registry:
        def get_cached_router(self, model_id: str) -> Any:
            return rw_router if model_id == "lab" else None

        def get_router_name(self, model_id: str) -> str:
            return "routewise" if model_id == "lab" else "fixed"

    variant = engine_variant(mode="router", model="lab", route_id=None)
    exp = running_experiment(variant=variant)
    store = _review_store(exp)
    rt = RuntimeSettings(store)
    await rt.refresh()
    gw = await gateway(
        experiments=(exp,),
        router=shared_router,
        user_ctx=CALLER,
        settings=rt,
    )
    gw.runner._registry = _Registry()

    recorded_failures: list[str] = []
    orig_record_failure = rw_router._health_registry.record_failure

    def _spy_record_failure(endpoint_id: str, *args: Any, **kwargs: Any) -> Any:
        recorded_failures.append(endpoint_id)
        return orig_record_failure(endpoint_id, *args, **kwargs)

    rw_router._health_registry.record_failure = _spy_record_failure  # type: ignore[method-assign]

    recorded_observations: list[Any] = []
    orig_record_observation = rw_router.record_observation

    def _spy_record_observation(obs: Any) -> None:
        recorded_observations.append(obs)
        orig_record_observation(obs)

    rw_router.record_observation = _spy_record_observation  # type: ignore[method-assign]

    try:
        response = await gw.post(body={"stream": stream})
        assert response.status_code == 200
        await asyncio.wait_for(primary_started.wait(), timeout=3)
        if switch == "site":
            await config_store.write([row("SITE_CONFIGURATION", _site_doc(None))])
            await app_config.refresh()
            assert not feature_enabled()
        elif switch == "runtime":
            async with _review_admin(gw, store, rt) as admin:
                off = await admin.patch("/admin/experiments/settings", json={"enabled": False})
                assert off.status_code == 200 and not off.json()["enabled"]
        assert gw.runner.watching() == (switch == "unchanged")
        fail_primary.set()
        await gw.shadows_end()
        assert gw.runner.status()["in_flight"] == 0
        assert gw.runner.handoff_report()["running"] == 0
    finally:
        fail_primary.set()
        await gw.close()

    [paired] = gw.store.merged().values()
    assert len(gw.prod.calls) == 1
    primary_ep = attempts[0][0]
    backup_ep = "lab:rw-two" if primary_ep == "lab:rw-one" else "lab:rw-one"
    if switch == "unchanged":
        assert len(attempts) == 2 and paired.shadow.status == "ok"
    else:
        assert len(attempts) == 1, attempts
        assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", "experiments_off")
        assert backup_ep not in recorded_failures
        assert recorded_observations == []


@pytest.mark.parametrize("stream", [True, False])
async def test_adapter_key_rotation_retry_aborts_when_switch_turns_off(stream):
    """Switching off mid-attempt stops adapter-internal key rotation before the second key sends."""
    config_store = FakeAppConfigStore([row("SITE_CONFIGURATION", _site_doc(True))])
    await app_config.load(config_store, bootstrap=False)
    app_config.attach(config_store)
    key1_started = asyncio.Event()
    fail_key1 = asyncio.Event()
    keys_sent: list[str] = []

    class _KeyRotatingCandidate(Upstream):
        async def _wait(self, messages, params):
            for key in ("sk-key-1", "sk-key-2"):
                req_ctx.validate_upstream_send(self, api_key=key)
                keys_sent.append(key)
                if key == "sk-key-1":
                    key1_started.set()
                    await fail_key1.wait()
                    continue
                await super()._wait(messages, params)
                return

    candidate = _KeyRotatingCandidate(model_config("candidate"), text="B")
    exp = running_experiment(variant=engine_variant(route_id=CANDIDATE))
    store = _review_store(exp)
    rt = RuntimeSettings(store)
    await rt.refresh()
    gw = await gateway(candidate, experiments=(exp,), user_ctx=CALLER, settings=rt)
    try:
        response = await gw.post(body={"stream": stream})
        assert response.status_code == 200
        await asyncio.wait_for(key1_started.wait(), timeout=3)
        await config_store.write([row("SITE_CONFIGURATION", _site_doc(None))])
        await app_config.refresh()
        assert not feature_enabled()
        fail_key1.set()
        await gw.shadows_end()
        assert gw.runner.status()["in_flight"] == 0
    finally:
        fail_key1.set()
        await gw.close()

    [paired] = gw.store.merged().values()
    assert len(gw.prod.calls) == 1
    assert keys_sent == ["sk-key-1"]
    assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", "experiments_off")


@pytest.mark.parametrize("stream", [True, False])
async def test_messages_target_key_rotation_retry_aborts_when_switch_turns_off(stream):
    """_GuardedMessagesAdapter re-checks before_dispatch via send_validator on key rotation."""
    from serving.experiments.variants import MessagesTarget, Route, ServingPlan

    enabled = True
    keys_sent: list[str] = []

    class _MessagesKeyAdapter:
        config = model_config("candidate")

        async def messages(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal enabled
            for key in ("sk-msg-1", "sk-msg-2"):
                req_ctx.validate_upstream_send(self, api_key=key)
                keys_sent.append(key)
                if key == "sk-msg-1":
                    enabled = False
                    continue
                return {"id": "msg_1", "content": []}
            return {"id": "msg_1", "content": []}

        async def stream_messages(self, *args: Any, **kwargs: Any):
            nonlocal enabled
            for key in ("sk-msg-1", "sk-msg-2"):
                req_ctx.validate_upstream_send(self, api_key=key)
                keys_sent.append(key)
                if key == "sk-msg-1":
                    enabled = False
                    continue
                yield {"type": "message_stop"}
                return

    def _before_dispatch() -> None:
        if not enabled:
            raise asyncio.CancelledError("experiments_off")

    adapter = _MessagesKeyAdapter()
    route = Route(
        model_id=MODEL,
        route_id=CANDIDATE,
        endpoint_id=CANDIDATE,
        adapter=adapter,
        weight=0.0,
        exclusion=None,
    )
    target = MessagesTarget(
        ServingPlan(MODEL, CANDIDATE, route=route),
        experiment_id=EXPERIMENT_ID,
        before_dispatch=_before_dispatch,
    )
    with pytest.raises(asyncio.CancelledError, match="experiments_off"):
        if stream:
            async for _ in target.adapter.stream_messages(body={}):
                pass
        else:
            await target.adapter.messages(body={})
    assert keys_sent == ["sk-msg-1"]


@pytest.mark.parametrize("stream", [False, True])
async def test_messages_target_pooled_connection_does_not_retain_guard_closure(stream):
    """_GuardedMessagesAdapter clears dispatch guard and ends its send check on completion."""
    from serving.adapters import attempt_context
    from serving.experiments.variants import MessagesTarget, Route, ServingPlan

    class _GuardSentinel:
        pass

    kept_contexts: list[contextvars.Context] = []

    class _PooledMessagesAdapter:
        config = model_config("candidate")

        async def messages(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            req_ctx.validate_upstream_send(self, api_key="sk-msg")
            kept_contexts.append(contextvars.copy_context())
            return {"id": "msg_1", "content": []}

        async def stream_messages(self, *args: Any, **kwargs: Any):
            req_ctx.validate_upstream_send(self, api_key="sk-msg")
            kept_contexts.append(contextvars.copy_context())
            yield {"type": "message_stop"}

    adapter = _PooledMessagesAdapter()
    route = Route(
        model_id=MODEL,
        route_id=CANDIDATE,
        endpoint_id=CANDIDATE,
        adapter=adapter,
        weight=0.0,
        exclusion=None,
    )

    async def run() -> tuple[weakref.ref[_GuardSentinel], weakref.ref[_GuardSentinel]]:
        guard_sentinel = _GuardSentinel()
        outer_guard_sentinel = _GuardSentinel()

        def _before_dispatch() -> None:
            _ = guard_sentinel

        def _outer_guard() -> None:
            _ = outer_guard_sentinel

        target = MessagesTarget(
            ServingPlan(MODEL, CANDIDATE, route=route),
            experiment_id=EXPERIMENT_ID,
            before_dispatch=_before_dispatch,
        )
        with attempt_context.push_dispatch_guard(_outer_guard):
            if stream:
                async for _ in target.adapter.stream_messages(body={}):
                    pass
            else:
                await target.adapter.messages(body={})
        return weakref.ref(guard_sentinel), weakref.ref(outer_guard_sentinel)

    guard_ref, outer_guard_ref = await run()
    gc.collect()

    assert len(kept_contexts) == 1
    assert guard_ref() is None
    assert outer_guard_ref() is None
    assert kept_contexts[0].run(attempt_context.get_dispatch_guard) is None
    with pytest.raises(RuntimeError, match="the attempt has ended"):
        kept_contexts[0].run(req_ctx.validate_upstream_send, adapter, api_key="sk-msg")


async def test_router_stream_does_not_yield_fallback_routing_chunk_after_switch_off():
    """Pre-content fallback _routing chunks are aborted before yielding once experiments turn off."""
    from serving.experiments.variants import EngineDispatch, ServingPlan

    enabled = True
    closed = False

    class _FallbackRoutingRouter:
        async def stream_chat_completion(
            self, model_id: str, messages: list[dict[str, Any]], **params: Any
        ):
            nonlocal enabled, closed
            try:
                yield {"choices": [], "_routing": {"endpoint_id": "lab:rw-one"}}
                enabled = False
                yield {"choices": [], "_routing": {"endpoint_id": "lab:rw-two", "fallback": True}}
                yield {"choices": [{"delta": {"content": "should-not-arrive"}}]}
            finally:
                closed = True

    def _before_dispatch() -> None:
        if not enabled:
            raise asyncio.CancelledError("experiments_off")

    dispatch = EngineDispatch(
        ServingPlan("lab", "router:lab", router=_FallbackRoutingRouter()),
        experiment_id=EXPERIMENT_ID,
        before_dispatch=_before_dispatch,
    )
    yielded: list[Any] = []
    with pytest.raises(asyncio.CancelledError, match="experiments_off"):
        async for chunk in dispatch.stream_chat_completion(
            MODEL, [{"role": "user", "content": "Hi"}]
        ):
            yielded.append(chunk)

    assert len(yielded) == 1
    assert yielded[0]["_routing"]["endpoint_id"] == "lab:rw-one"
    assert closed is True
    assert dispatch._aborted is True


async def test_review_rollback_signals_after_missed_refresh(monkeypatch):
    """Per-worker live signals reject rollback after a missed refresh and pass only once quiesced."""
    from serving.servers import handoff

    offer_experiments(monkeypatch)
    exp = running_experiment(variant=engine_variant(route_id=CANDIDATE))
    store = _review_store(exp)
    rt = RuntimeSettings(store)
    await rt.refresh()
    candidate = _candidate()
    gw = await gateway(candidate, experiments=(exp,), settings=rt)
    try:
        # Another worker saves 'off'. This process misses its first scheduled refresh.
        assert await store.compare_and_set_setting(
            EXPERIMENTS_ENABLED_KEY, "True", "False", "bool", "admin-1"
        )
        original = store.list_settings.side_effect
        store.list_settings.side_effect = ConnectionError("one missed refresh")
        with pytest.raises(ConnectionError):
            await rt.refresh()
        store.list_settings.side_effect = original
        # Simulate t=12 s, after a normal refresh + watch, before the 60 s stale cutoff.
        rt._last_refresh_at = time.monotonic() - 12
        gw.runner.watch_once()
        async with _review_admin(gw, store, rt) as admin:
            response = await admin.get("/admin/experiments")
        assert response.status_code == 200
        body = response.json()
        # Stored DB state already says off, and no shadow is currently running.
        assert body["settings"]["enabled"] is False
        assert [e["active"] for e in body["experiments"]] == [False]
        report = handoff.status(gw.services)["experiments"]
        assert report["running"] == 0
        # Per-worker live status MUST still report watching=True / enabled=True and fail rollback check.
        worker = body["worker"]
        assert worker is not None
        assert worker["instance"] == restart.INSTANCE_ID
        assert worker["runner_configured"] is True
        assert worker["enabled"] is True
        assert worker["watching"] is True
        assert worker_quiesced_for_rollback(worker) is False
        assert report["enabled"] is True
        assert report["watching"] is True
        assert worker_quiesced_for_rollback(report) is False
        print(
            "ADMIN_ENABLED",
            body["settings"]["enabled"],
            "ACTIVE",
            body["experiments"][0]["active"],
            "RUNNING",
            report["running"],
            "WORKER_WATCHING",
            worker["watching"],
            "HANDOFF_WATCHING",
            report["watching"],
            "QUIESCED_BEFORE",
            worker_quiesced_for_rollback(worker),
            worker_quiesced_for_rollback(report),
        )
        assert (await gw.post()).status_code == 200
        await gw.shadows_end()
        before = len(candidate.calls)
        assert before == 1

        # After a successful refresh + watch_once, both per-worker signals confirm quiesced.
        await rt.refresh()
        gw.runner.watch_once()
        assert not gw.runner.watching()
        async with _review_admin(gw, store, rt) as admin:
            response_after = await admin.get("/admin/experiments")
        assert response_after.status_code == 200
        worker_after = response_after.json()["worker"]
        report_after = handoff.status(gw.services)["experiments"]
        assert worker_after["runner_configured"] is True
        assert worker_after["enabled"] is False
        assert worker_after["watching"] is False
        assert worker_after["running"] == 0
        assert worker_after["unwritten"] == 0
        assert worker_after["finished"] is True
        assert worker_quiesced_for_rollback(worker_after) is True
        assert report_after["enabled"] is False
        assert report_after["watching"] is False
        assert report_after["running"] == 0
        assert report_after["unwritten"] == 0
        assert report_after["finished"] is True
        assert worker_quiesced_for_rollback(report_after) is True

        assert (await gw.post()).status_code == 200
        await gw.shadows_end()
        print("NEW SHADOWS BEFORE REFRESH", before, "AFTER", len(candidate.calls) - before)
        assert len(candidate.calls) == before
    finally:
        await gw.close()


def test_worker_quiesced_for_rollback_fail_closed_cases():
    """worker_quiesced_for_rollback fails closed when any required field is missing, stale, or bad."""
    quiesced = {
        "runner_configured": True,
        "site_config_valid": True,
        "site_config_fresh": True,
        "settings_fresh": True,
        "snapshot_fresh": True,
        "kill_switch_loaded": True,
        "kill_switch_off": True,
        "enabled": False,
        "watching": False,
        "running": 0,
        "unwritten": 0,
        "finished": True,
    }
    assert worker_quiesced_for_rollback(quiesced) is True
    assert (
        worker_quiesced_for_rollback(
            ExperimentWorkerStatus(
                instance="inst-1",
                runner_configured=True,
                site_config_valid=True,
                site_config_fresh=True,
                settings_fresh=True,
                snapshot_fresh=True,
                kill_switch_loaded=True,
                kill_switch_off=True,
                feature_enabled=True,
                enabled=False,
                watching=False,
                running=0,
                unwritten=0,
                finished=True,
            )
        )
        is True
    )
    # Dropping any single required key must fail closed (no missing-key pass-through).
    for key in quiesced:
        without = {k: v for k, v in quiesced.items() if k != key}
        assert worker_quiesced_for_rollback(without) is False, f"expected False without {key}"

    assert worker_quiesced_for_rollback(None) is False
    assert worker_quiesced_for_rollback({}) is False
    assert worker_quiesced_for_rollback({**quiesced, "runner_configured": False}) is False
    assert worker_quiesced_for_rollback({**quiesced, "site_config_valid": False}) is False
    assert worker_quiesced_for_rollback({**quiesced, "site_config_fresh": False}) is False
    assert worker_quiesced_for_rollback({**quiesced, "settings_fresh": False}) is False
    assert worker_quiesced_for_rollback({**quiesced, "snapshot_fresh": False}) is False
    assert worker_quiesced_for_rollback({**quiesced, "kill_switch_loaded": False}) is False
    assert worker_quiesced_for_rollback({**quiesced, "kill_switch_off": False}) is False
    assert worker_quiesced_for_rollback({**quiesced, "enabled": True}) is False
    assert worker_quiesced_for_rollback({**quiesced, "watching": True}) is False
    assert worker_quiesced_for_rollback({**quiesced, "running": 1}) is False
    assert worker_quiesced_for_rollback({**quiesced, "unwritten": 1}) is False
    assert worker_quiesced_for_rollback({**quiesced, "finished": False}) is False
    assert worker_quiesced_for_rollback({**quiesced, "running": False}) is False
    assert worker_quiesced_for_rollback({**quiesced, "unwritten": False}) is False


async def test_list_experiments_hides_worker_diagnostics_on_filtered_research_projection(
    monkeypatch,
):
    """Admin listings include live worker diagnostics; external ``only=`` projections omit them."""
    offer_experiments(monkeypatch)
    exp = running_experiment(variant=engine_variant(route_id=CANDIDATE))
    store = _review_store(exp)
    rt = RuntimeSettings(store)
    await rt.refresh()
    gw = await gateway(_candidate(), experiments=(exp,), settings=rt)
    gw.services.experiment_resolver = gw.runner._resolver
    gw.services.experiment_store = gw.store
    try:
        admin_listing = await experiment_control.list_experiments(gw.services, store)
        assert admin_listing.worker is not None
        assert admin_listing.worker.instance == restart.INSTANCE_ID
        assert admin_listing.worker.runner_configured is True
        assert admin_listing.worker.watching is True

        research_listing = await experiment_control.list_experiments(
            gw.services, store, only=is_research_id
        )
        assert research_listing.worker is None

        gw.services.experiment_runner = None
        unconfigured = experiment_control.worker_status(gw.services)
        assert unconfigured.runner_configured is False
        assert worker_quiesced_for_rollback(unconfigured) is False
    finally:
        await gw.close()


@pytest.mark.parametrize("guarded", ["control", "guard", "gateway_free", "gateway_busy"])
async def test_review_router_stream_keeps_engine_slot(guarded, monkeypatch):
    """An enabled experiment should retain the same attempt controls across _routing."""
    from routing.offload import OffloadPolicy
    from routing.routers import FixedRouter
    from serving.adapters import attempt_context
    from serving.adapters.upstream_limiter import EngineHold, UpstreamConcurrencyLimiter
    from serving.experiments.variants import EngineDispatch, ServingPlan

    class Policies:
        def get_offload_policy(self, model_id):
            return OffloadPolicy("one", 3.0, engine_queue_limit=1)

    limiter = UpstreamConcurrencyLimiter()
    seen = []

    class Probe(Upstream):
        async def _wait(self, messages, params):
            state = attempt_context.get_attempt_state()
            slot = await limiter.acquire(
                self.config.provider,
                None,
                base_url=self.config.base_url,
                deployment_type="self_hosted",
            )
            try:
                seen.append(
                    (
                        state.model,
                        state.provider,
                        state.dispatch_watch is not None,
                        getattr(state.engine_hold, "limit", None),
                        slot.held,
                    )
                )
                await super()._wait(messages, params)
            finally:
                slot.release()

    target = Probe(model_config("one", model="lab", deployment_type="self_hosted"), text="B")
    router = FixedRouter(offload_policy_resolver=Policies())
    if guarded.startswith("gateway"):
        offer_experiments(monkeypatch)
        occupied = None
        if guarded == "gateway_busy":
            with attempt_context.push_attempt_state(engine_hold=EngineHold(1)):
                occupied = await limiter.acquire(
                    target.config.provider,
                    None,
                    base_url=target.config.base_url,
                    deployment_type="self_hosted",
                )
            assert occupied.held
        exp = running_experiment(variant=engine_variant(mode="router", model="lab", route_id=None))
        gw = await gateway(
            experiments=(exp,),
            extra_routes={"lab": [(target, 1.0)]},
            roles={"lab": "admin"},
            router=router,
            user_ctx=CALLER,
        )
        try:
            resp = await gw.post(body={"stream": True})
            assert resp.status_code == 200
            await gw.shadows_end()
        finally:
            if occupied is not None:
                occupied.release()
            await gw.close()
        assert len(gw.prod.calls) == 1
        if guarded == "gateway_busy":
            [paired] = gw.store.merged().values()
            print(
                "BUSY_ENGINE",
                len(target.calls),
                "SHADOW",
                paired.shadow.status,
                paired.shadow.error_class,
            )
            # The only place remains occupied. Shadows cannot wait or skip the engine limit.
            assert not target.calls
            return
    else:
        router.register_route("lab", [(target, 1.0)], required_role="admin")
        dispatch = EngineDispatch(
            ServingPlan("lab", "router:lab", router=router),
            experiment_id=EXPERIMENT_ID,
            before_dispatch=(lambda: None) if guarded == "guard" else None,
        )
        output = [f async for f in dispatch.stream_chat_completion(MODEL, _CHAT["messages"])]
        assert "_routing" in output[0]
    assert len(target.calls) == 1
    print("GUARDED", guarded, "ATTEMPT", seen)
    assert seen == [("lab", target.config.provider, True, 1, True)]


@pytest.mark.parametrize("early_close", [False, True])
async def test_review_router_guard_is_removed_after_header(early_close):
    """The dispatcher must not leave its callbacks in the caller's ContextVars."""
    from routing.routers import FixedRouter
    from serving.adapters import attempt_context
    from serving.experiments.variants import EngineDispatch, ServingPlan

    target = Upstream(model_config("one", model="lab"), text="B")
    router = FixedRouter()
    router.register_route("lab", [(target, 1.0)], required_role="admin")
    dispatch = EngineDispatch(
        ServingPlan("lab", "router:lab", router=router),
        experiment_id=EXPERIMENT_ID,
        before_dispatch=lambda: None,
    )
    before = attempt_context.raw_attempt_state()
    stream = dispatch.stream_chat_completion(MODEL, _CHAT["messages"])
    try:
        assert "_routing" in await anext(stream)
        if not early_close:
            async for _ in stream:
                pass
    finally:
        await stream.aclose()
    after = attempt_context.raw_attempt_state()
    print(
        "EARLY_CLOSE",
        early_close,
        "SAME_CONTEXT",
        after is before,
        "HAS_VALIDATOR",
        callable(getattr(after, "send_validator", None)),
    )
    assert after is before


@pytest.mark.parametrize("case", ["12s", "61s", "unconfigured", "fresh_off"])
async def test_review_rollback_requires_refresh_confirmation(monkeypatch, case):
    """A stale or unavailable worker must not count as an acknowledgement of the DB change."""
    from serving.servers import handoff

    offer_experiments(monkeypatch)
    exp = running_experiment(variant=engine_variant(route_id=CANDIDATE))
    store = _review_store(exp)
    rt = RuntimeSettings(store)
    await rt.refresh()
    gw = await gateway(_candidate(), experiments=(exp,), settings=rt)
    try:
        assert await store.compare_and_set_setting(
            EXPERIMENTS_ENABLED_KEY, "True", "False", "bool", "admin-1"
        )
        if case == "fresh_off":
            await rt.refresh()
        elif case == "unconfigured":
            gw.services.experiment_runner = None
        else:
            original = store.list_settings.side_effect
            store.list_settings.side_effect = ConnectionError("worker missed refresh")
            with pytest.raises(ConnectionError):
                await rt.refresh()
            store.list_settings.side_effect = original
            rt._last_refresh_at = time.monotonic() - (12 if case == "12s" else 61)
        gw.runner.watch_once()
        async with _review_admin(gw, store, rt) as admin:
            response = await admin.get("/admin/experiments")
        assert response.status_code == 200
        body = response.json()
        assert body["settings"]["enabled"] is False
        worker = body["worker"]
        report = handoff.status(gw.services)["experiments"]
        accepted = (worker_quiesced_for_rollback(worker), worker_quiesced_for_rollback(report))
        print(
            "CASE",
            case,
            "CACHE",
            rt.get_cached(EXPERIMENTS_ENABLED_KEY),
            "FRESH",
            worker["settings_fresh"],
            "ENABLED",
            worker["enabled"],
            "CONFIGURED",
            worker["runner_configured"],
            "ACCEPTED",
            accepted,
        )
        expected = case == "fresh_off"
        assert accepted == (expected, expected)
    finally:
        gw.services.experiment_runner = gw.runner
        await gw.close()


@pytest.mark.parametrize("mode", ["router", "route"])
@pytest.mark.parametrize("outcome", ["normal", "error", "cancel", "early_close"])
async def test_stream_restores_non_none_outer_attempt_state_and_dispatch_guard(mode, outcome):
    """Both router and route streams restore non-None outer attempt state and dispatch guard."""
    from routing.routers import FixedRouter
    from serving.adapters import attempt_context
    from serving.experiments.variants import EngineDispatch, Route, ServingPlan

    class _ModeUpstream(Upstream):
        async def _wait(self, messages, params):
            if outcome == "error":
                raise ConnectionError("upstream boom")
            if outcome == "cancel":
                raise asyncio.CancelledError("caller cancelled")
            await super()._wait(messages, params)

    target = _ModeUpstream(model_config("one", model="lab"), text="B")
    if mode == "router":
        router = FixedRouter()
        router.register_route("lab", [(target, 1.0)], required_role="admin")
        plan = ServingPlan("lab", "router:lab", router=router)
    else:
        route = Route(
            model_id="lab",
            route_id="lab:one",
            endpoint_id="lab:one",
            adapter=target,
            weight=0.0,
            exclusion=None,
        )
        plan = ServingPlan("lab", "lab:one", route=route)

    dispatch = EngineDispatch(
        plan,
        experiment_id=EXPERIMENT_ID,
        before_dispatch=lambda: None,
    )
    outer_guard_calls = 0

    def _outer_guard() -> None:
        nonlocal outer_guard_calls
        outer_guard_calls += 1

    with (
        attempt_context.push_attempt_state(model="outer-m", provider="outer-p", priority=7),
        attempt_context.push_dispatch_guard(_outer_guard),
    ):
        before_state = attempt_context.raw_attempt_state()
        before_guard = attempt_context.get_dispatch_guard()
        assert before_state is not None
        assert before_guard is _outer_guard

        stream = dispatch.stream_chat_completion(MODEL, _CHAT["messages"])
        try:
            first = await anext(stream)
            assert "_routing" in first
            if outcome == "normal":
                chunks = [c async for c in stream]
                assert chunks
            elif outcome == "error":
                with pytest.raises(Exception, match="upstream boom"):
                    async for _ in stream:
                        pass
            elif outcome == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    async for _ in stream:
                        pass
        finally:
            await stream.aclose()

        assert attempt_context.raw_attempt_state() is before_state
        assert attempt_context.get_dispatch_guard() is before_guard
        assert outer_guard_calls >= (1 if mode == "router" or outcome != "early_close" else 0)


@pytest.mark.parametrize("busy", [False, True])
async def test_router_fallback_stream_keeps_engine_slot(busy, monkeypatch):
    """Streaming fallback retains engine_hold and attempt context on the backup endpoint."""
    from routing.offload import OffloadPolicy
    from routing.routers import FixedRouter
    from serving.adapters import attempt_context
    from serving.adapters.upstream_limiter import EngineHold, UpstreamConcurrencyLimiter

    class Policies:
        def get_offload_policy(self, model_id):
            return OffloadPolicy("offload-none", 3.0, engine_queue_limit=1)

    limiter = UpstreamConcurrencyLimiter()
    attempts: list[str] = []
    backup_seen: list[tuple[Any, ...]] = []

    class FallbackProbe(Upstream):
        async def _wait(self, messages, params):
            attempts.append(self.config.endpoint_id)
            if len(attempts) == 1:
                raise ConnectionError("primary failed before first token")
            state = attempt_context.get_attempt_state()
            slot = await limiter.acquire(
                self.config.provider,
                None,
                base_url=self.config.base_url,
                deployment_type="self_hosted",
            )
            try:
                backup_seen.append(
                    (
                        state.model,
                        state.provider,
                        state.dispatch_watch is not None,
                        getattr(state.engine_hold, "limit", None),
                        slot.held,
                    )
                )
                await super()._wait(messages, params)
            finally:
                slot.release()

    targets = [
        FallbackProbe(model_config(name, model="lab", deployment_type="self_hosted"), text="B")
        for name in ("one", "two")
    ]
    router = FixedRouter(offload_policy_resolver=Policies())
    offer_experiments(monkeypatch)
    occupied: list[Any] = []
    if busy:
        with attempt_context.push_attempt_state(engine_hold=EngineHold(1)):
            for target in targets:
                slot = await limiter.acquire(
                    target.config.provider,
                    None,
                    base_url=target.config.base_url,
                    deployment_type="self_hosted",
                )
                assert slot.held
                occupied.append(slot)
    exp = running_experiment(variant=engine_variant(mode="router", model="lab", route_id=None))
    gw = await gateway(
        experiments=(exp,),
        extra_routes={"lab": [(target, 1.0) for target in targets]},
        roles={"lab": "admin"},
        router=router,
        user_ctx=CALLER,
    )
    try:
        resp = await gw.post(body={"stream": True})
        assert resp.status_code == 200
        await gw.shadows_end()
    finally:
        for slot in occupied:
            slot.release()
        await gw.close()

    assert len(gw.prod.calls) == 1
    assert len(attempts) >= 2
    assert attempts[1] != attempts[0]
    backup_target = next(t for t in targets if t.config.endpoint_id == attempts[1])
    [paired] = gw.store.merged().values()
    if busy:
        assert not backup_target.calls
        assert not backup_seen
        assert paired.shadow.status != "ok"
    else:
        assert len(backup_target.calls) == 1
        assert backup_seen == [("lab", backup_target.config.provider, True, 1, True)]
        assert paired.shadow.status == "ok"


@pytest.mark.parametrize(
    "case",
    [
        "stale_after_off",
        "invalid_site_config",
        "stale_site_config",
        "stale_snapshot",
        "never_refreshed_settings",
    ],
)
async def test_rollback_rejects_stale_invalid_and_unrefreshed_worker_states(monkeypatch, case):
    """Rollback confirmation fails closed on stale-after-off, invalid/stale config, stale snapshot, or unrefreshed settings."""
    from serving.servers import handoff

    config_store = FakeAppConfigStore([row("SITE_CONFIGURATION", _site_doc(True))])
    await app_config.load(config_store, bootstrap=False)
    app_config.attach(config_store)
    exp = running_experiment(variant=engine_variant(route_id=CANDIDATE))
    store = _review_store(exp)
    rt = RuntimeSettings(store)
    if case != "never_refreshed_settings":
        await rt.refresh()
    gw = await gateway(_candidate(), experiments=(exp,), settings=rt)
    try:
        assert await store.compare_and_set_setting(
            EXPERIMENTS_ENABLED_KEY, "True", "False", "bool", "admin-1"
        )
        if case != "never_refreshed_settings":
            await rt.refresh()
        if case == "stale_after_off":
            rt._last_refresh_at = time.monotonic() - (STALE_AFTER_SECONDS + 1)
        elif case == "invalid_site_config":
            await config_store.write([row("SITE_CONFIGURATION", "{not valid json")])
            await app_config.refresh()
            assert site_config_valid() is False
        elif case == "stale_site_config":
            monkeypatch.setattr(app_config, "seconds_since_read", lambda: STALE_AFTER_SECONDS + 1)
            assert site_config_stale() is True
        elif case == "stale_snapshot":
            monkeypatch.setattr(gw.runner._resolver, "ready", lambda: False)
        elif case == "never_refreshed_settings":
            assert rt.seconds_since_refresh() is None

        gw.runner.watch_once()
        worker = experiment_control.worker_status(gw.services)
        report = handoff.status(gw.services)["experiments"]

        if case == "stale_after_off":
            assert worker.kill_switch_off is True
            assert worker.settings_fresh is False
            assert report["kill_switch_off"] is True
            assert report["settings_fresh"] is False
        elif case == "invalid_site_config":
            assert worker.site_config_valid is False
            assert report["site_config_valid"] is False
        elif case == "stale_site_config":
            assert worker.site_config_fresh is False
            assert report["site_config_fresh"] is False
        elif case == "stale_snapshot":
            assert worker.snapshot_fresh is False
            assert report["snapshot_fresh"] is False
        elif case == "never_refreshed_settings":
            assert worker.settings_fresh is False
            assert worker.kill_switch_loaded is False
            assert worker.kill_switch_off is False
            assert report["settings_fresh"] is False
            assert report["kill_switch_loaded"] is False
            assert report["kill_switch_off"] is False

        assert worker_quiesced_for_rollback(worker) is False
        assert worker_quiesced_for_rollback(report) is False
    finally:
        await gw.close()
