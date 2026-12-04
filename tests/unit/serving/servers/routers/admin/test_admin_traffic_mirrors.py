"""Admin endpoints for mirror tests (``/admin/routing/traffic-mirrors``).

A mirror test copies a sampled share of one model's requests to another
target. These tests drive the endpoints over a real ``FixedRouter`` and an
in-memory settings table. They cover who may start or widen a test (a signed-in
administrator who confirms, never ``ADMIN_TOKEN``) and who may stop, narrow or
delete one (any administrator, without confirming). They also cover which
targets a running test may name, optimistic saves, the global settings and the
result views.

The administrator's password is checked by the real re-authentication with a
stand-in hash, its attempts counted against the real sign-in limits.
"""

from __future__ import annotations

import base64
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.audit import AuditActor, AuditTarget
from serving.config.runtime_settings import RuntimeSettings
from serving.config.settings import settings
from serving.config.traffic_mirrors import (
    MAX_IN_FLIGHT_KEY,
    MAX_RUNNING_PER_SOURCE,
    MAX_TESTS,
    MIRRORING_ENABLED_KEY,
    MirrorTarget,
    TrafficMirrorResolver,
    TrafficMirrorTest,
    decode_test,
    encode_test,
    setting_key,
)
from serving.mirroring import targets as mirror_targets
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import reauthentication, traffic_mirrors
from serving.storage.traffic_mirror_store import DailySpend, _summary
from serving.utils import password as password_utils
from serving.utils.login_rate_limit import reset_login_rate_limit_state

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

ADMIN_TOKEN = {"Authorization": "Bearer test-admin"}
PASSWORD = "correct-admin-password"
PATH = "/admin/routing/traffic-mirrors"
#: The source model, which users reach through its ``primary`` route.
MODEL = "chat-a"
#: Another model users reach.
OTHER = "chat-b"
#: A model only administrators may use.
LAB = "lab-router"
#: A self-hosted engine that ``chat-b`` serves users from.
ENGINE_URL = "http://10.0.0.5:8000/v1"


class _StubRoute(BaseAdapter):
    """A route that is never dispatched: these endpoints read only its configuration.

    Each route has a key and host of its own unless given another route's.
    """

    def __init__(
        self,
        name: str,
        *,
        model_id: str = MODEL,
        base_url: str | None = None,
        api_key: str | None = None,
        deployment_type: str = "auto",
        kind: str | None = None,
        composite: bool = False,
    ) -> None:
        super().__init__(
            ModelConfig(
                id=model_id,
                name=model_id,
                provider=name,
                base_url=base_url or f"https://{name}.example/v1",
                api_key=api_key or f"sk-{name}",
                endpoint_id=f"{model_id}:{name}",
                route_metadata={"route_id": name},
                deployment_type=deployment_type,
                pricing={"prompt": "1", "completion": "2"},
            )
        )
        self.registered_kind = kind
        if composite:
            self.reports_leg_outcomes = True

    async def chat_completion(self, messages, **params):  # pragma: no cover - never dispatched
        raise AssertionError("not dispatched in admin tests")

    async def stream_chat_completion(self, messages, **params):  # pragma: no cover
        raise AssertionError("not dispatched in admin tests")
        yield


class _RouteStates:
    """Routes an administrator disabled, as ``RouteStateResolver`` reports them."""

    def __init__(self) -> None:
        self.excluded = {(MODEL, "off")}

    def is_excluded(self, model_id: str, route_id: str) -> bool:
        return (model_id, route_id) in self.excluded


class _DisabledProviders:
    def __init__(self) -> None:
        self.disabled: set[str] = set()

    def is_disabled(self, provider: str) -> bool:
        return provider in self.disabled


def _router() -> FixedRouter:
    router = FixedRouter()
    router.register_route(
        MODEL,
        [
            (_StubRoute("primary"), 1.0),
            # Another key at the same provider: a candidate users never reach.
            (_StubRoute("candidate", base_url="https://primary.example/v1"), 0.0),
            (_StubRoute("staging", kind="staging"), 0.0),
            (_StubRoute("shared-key", api_key="sk-primary"), 0.0),
            (_StubRoute("engine", base_url=ENGINE_URL, deployment_type="self_hosted"), 0.0),
            (_StubRoute("hedged", composite=True), 0.0),
            # Weighted, but disabled by an administrator (``_RouteStates``).
            (_StubRoute("off"), 0.5),
        ],
        aliases=["chat-a-latest"],
    )
    router.register_route(
        OTHER,
        [
            (_StubRoute("b-main", model_id=OTHER), 1.0),
            (
                _StubRoute(
                    "b-engine", model_id=OTHER, base_url=ENGINE_URL, deployment_type="self_hosted"
                ),
                1.0,
            ),
        ],
    )
    router.register_route(LAB, [(_StubRoute("lab", model_id=LAB), 1.0)], required_role="admin")
    return router


def _operational_store(rows: dict[str, dict[str, Any]]) -> MagicMock:
    """The settings rows the endpoints read and write, held in *rows*."""
    store = MagicMock()

    def put(key: str, value: str, value_type: str, updated_by: str | None) -> None:
        rows[key] = {
            "key": key,
            "value": value,
            "value_type": value_type,
            "updated_at": datetime.now(UTC),
            "updated_by": updated_by,
        }

    async def get_setting(key):
        row = rows.get(key)
        return dict(row) if row is not None else None

    async def list_settings():
        return [dict(rows[key]) for key in sorted(rows)]

    async def set_settings(batch, updated_by):
        for key, value, value_type in batch:
            put(key, value, value_type, updated_by)

    async def compare_and_set_setting(key, expected, value, value_type, updated_by):
        current = rows.get(key)
        if (current["value"] if current is not None else None) != expected:
            return False
        put(key, value, value_type, updated_by)
        return True

    async def delete_setting(key):
        return rows.pop(key, None) is not None

    store.get_setting = AsyncMock(side_effect=get_setting)
    store.list_settings = AsyncMock(side_effect=list_settings)
    store.set_settings = AsyncMock(side_effect=set_settings)
    store.compare_and_set_setting = AsyncMock(side_effect=compare_and_set_setting)
    store.delete_setting = AsyncMock(side_effect=delete_setting)
    store.list_model_visibility_overrides = AsyncMock(return_value=[])
    store.get_user_by_id = AsyncMock(return_value=None)
    store.list_user_identities = AsyncMock(return_value=[])
    store.consume_sso_reauth_proof = AsyncMock(return_value=False)
    return store


def _results_store() -> MagicMock:
    store = MagicMock()
    store.persist_text = True
    store.spend_today = AsyncMock(return_value={})
    store.delete_test_results = AsyncMock(return_value=True)
    store.summary = AsyncMock()
    store.list_samples = AsyncMock(return_value=([], None))
    store.get_sample = AsyncMock(return_value=None)
    return store


@dataclass
class _Mirrors:
    client: AsyncClient
    app: FastAPI
    rows: dict[str, dict[str, Any]]
    op_store: MagicMock
    router: FixedRouter
    route_states: _RouteStates
    disabled_providers: _DisabledProviders
    resolver: TrafficMirrorResolver
    store: MagicMock
    audit: AsyncMock
    runtime: RuntimeSettings

    def seed(self, test: TrafficMirrorTest) -> None:
        """Store *test* as another process, or an earlier save, left it."""
        key = setting_key(test.test_id)
        self.rows[key] = {
            "key": key,
            "value": encode_test(test),
            "value_type": "json",
            "updated_at": test.updated_at,
            "updated_by": test.updated_by,
        }

    def stored(self, test_id: str = "cand") -> TrafficMirrorTest:
        return decode_test(self.rows[setting_key(test_id)]["value"])

    def switch_on(self) -> None:
        self.rows[MIRRORING_ENABLED_KEY] = {
            "key": MIRRORING_ENABLED_KEY,
            "value": "true",
            "value_type": "bool",
        }

    def route(self, model_id: str, name: str) -> BaseAdapter:
        (route,) = (
            adapter
            for adapter, _weight, _endpoint_id in self.router.routes[model_id].raw_adapters
            if adapter.config.route_metadata["route_id"] == name
        )
        return route


@pytest.fixture
async def mirrors(monkeypatch) -> AsyncIterator[_Mirrors]:
    rows: dict[str, dict[str, Any]] = {}
    op_store = _operational_store(rows)
    router = _router()
    route_states, disabled_providers = _RouteStates(), _DisabledProviders()
    router.route_state_resolver = route_states
    router.disabled_provider_resolver = disabled_providers
    resolver = TrafficMirrorResolver(op_store)
    await resolver.load_all()
    store = _results_store()
    runtime = RuntimeSettings(op_store)

    app = FastAPI()
    install_exception_handlers(app)
    app.state.services = AppServices(
        router=router,
        operational_store=op_store,
        runtime_settings=runtime,
        traffic_mirror_resolver=resolver,
        traffic_mirror_store=store,
    )
    app.include_router(admin_router.router)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    audit = AsyncMock()
    monkeypatch.setattr(traffic_mirrors, "log_admin_action", audit)
    for name, value in (
        ("login_rate_limit_per_15min", 5),
        ("login_account_rate_limit_per_15min", 50),
        ("login_rate_limit_per_hour_per_ip", 20),
    ):
        monkeypatch.setattr(settings, name, value)
    reset_login_rate_limit_state()
    traffic_mirrors._SUMMARY_CACHE.clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield _Mirrors(
            client=client,
            app=app,
            rows=rows,
            op_store=op_store,
            router=router,
            route_states=route_states,
            disabled_providers=disabled_providers,
            resolver=resolver,
            store=store,
            audit=audit,
            runtime=runtime,
        )
    traffic_mirrors._SUMMARY_CACHE.clear()
    reset_login_rate_limit_state()


@pytest.fixture
def console_admin(mirrors, monkeypatch) -> _Mirrors:
    """An administrator signed in to the console, session ``sid-1``, with a password."""

    async def console_session(request: Request) -> str:
        request.state.admin_user_id = "u-admin"
        request.state.admin_session_id = "sid-1"
        request.state.audit_actor = AuditActor.admin("u-admin", "127.0.0.1")
        return "admin@example.com"

    mirrors.app.dependency_overrides[verify_admin_access] = console_session
    mirrors.op_store.get_user_by_id = AsyncMock(
        return_value={
            "id": "u-admin",
            "email": "admin@example.com",
            "password_hash": "stored-hash",
            "phone": None,
            "phone_verified": False,
        }
    )
    monkeypatch.setattr(password_utils, "verify_password", lambda plain, _hash: plain == PASSWORD)
    # No authenticator on the account.
    monkeypatch.setattr(reauthentication, "confirmed_by_two_factor", AsyncMock(return_value=False))
    return mirrors


def _body(**changes: Any) -> dict[str, Any]:
    """A save of test ``cand``: a tenth of ``chat-a``'s requests to its unweighted candidate."""
    body: dict[str, Any] = {
        "name": "Candidate engine",
        "source_model": MODEL,
        "target": {"mode": "route", "model": MODEL, "route_id": "candidate"},
        "rate": 0.1,
    }
    body.update(changes)
    return body


def _test(test_id: str = "cand", **changes: Any) -> TrafficMirrorTest:
    """Test ``cand`` as ``_body`` saves it, created an hour ago."""
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "test_id": test_id,
        "name": "Candidate engine",
        "source_model": MODEL,
        "target": MirrorTarget(mode="route", model=MODEL, route_id="candidate"),
        "rate": 0.1,
        "salt": "salt-1",
        "expires_at": now + timedelta(days=3),
        "created_at": now - timedelta(hours=1),
        "created_by": "u-admin",
        "updated_at": now - timedelta(hours=1),
        "updated_by": "u-admin",
    }
    fields.update(changes)
    return TrafficMirrorTest(**fields)


async def _start(mirrors: _Mirrors, test_id: str = "cand", **changes: Any) -> dict[str, Any]:
    """Start a new test as the confirmed console administrator."""
    response = await mirrors.client.put(
        f"{PATH}/{test_id}", json=_body(state="running", password=PASSWORD, **changes)
    )
    assert response.status_code == 200, response.text
    return response.json()


def _audited(mirrors: _Mirrors) -> dict[str, Any]:
    """The last audit row's arguments."""
    return mirrors.audit.await_args.kwargs


# -- the list and access ------------------------------------------------------


async def test_nothing_is_listed_before_a_test_is_saved(mirrors):
    response = await mirrors.client.get(PATH, headers=ADMIN_TOKEN)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["settings"] == {"enabled": False, "max_in_flight": 8, "retention_days": 30}
    assert body["snapshot_fresh"] is True
    assert (body["tests"], body["unreadable"]) == ([], [])
    assert body["limits"]["max_tests"] == MAX_TESTS
    assert body["limits"]["max_running_per_source"] == MAX_RUNNING_PER_SOURCE
    assert body["limits"]["shared_capacity_max_in_flight"] == 2
    assert body["limits"]["text_storage_available"] is True


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", PATH, None),
        ("GET", f"{PATH}/settings", None),
        ("PATCH", f"{PATH}/settings", {"enabled": False}),
        ("GET", f"{PATH}/cand", None),
        ("PUT", f"{PATH}/cand", _body()),
        ("POST", f"{PATH}/cand/stop", None),
        ("DELETE", f"{PATH}/cand", None),
        ("GET", f"{PATH}/cand/summary", None),
        ("GET", f"{PATH}/cand/pairs", None),
        ("GET", f"{PATH}/cand/pair?request_id=r-1", None),
    ],
)
async def test_every_endpoint_needs_an_administrator(mirrors, method, path, body):
    mirrors.seed(_test())

    response = await mirrors.client.request(method, path, json=body)

    assert response.status_code == 401
    mirrors.op_store.compare_and_set_setting.assert_not_awaited()
    mirrors.op_store.delete_setting.assert_not_awaited()
    mirrors.audit.assert_not_awaited()


async def test_the_settings_path_is_not_a_test_id(mirrors):
    settings_read = await mirrors.client.get(f"{PATH}/settings", headers=ADMIN_TOKEN)
    saved = await mirrors.client.put(f"{PATH}/settings", headers=ADMIN_TOKEN, json=_body())

    assert settings_read.status_code == 200
    assert settings_read.json()["enabled"] is False
    assert saved.status_code == 400
    assert "not 'settings'" in saved.json()["detail"]
    assert mirrors.rows == {}


# -- confirmation -------------------------------------------------------------


async def test_the_admin_token_saves_a_stopped_test_but_cannot_start_it(mirrors):
    created = await mirrors.client.put(f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body())

    assert created.status_code == 200, created.text
    item = created.json()
    assert (item["state"], item["version"]) == ("stopped", 1)
    assert (item["active"], item["inactive_reason"]) == (False, "stopped")
    assert item["applied_here"] is True
    assert item["salt"]
    runs_for = datetime.fromisoformat(item["expires_at"]) - datetime.now(UTC)
    assert timedelta(days=6, hours=23) < runs_for <= timedelta(days=7)
    assert _audited(mirrors)["action"] == "routing.traffic_mirrors.create"
    assert _audited(mirrors)["target"] == AuditTarget.traffic_mirror("cand")
    assert _audited(mirrors)["details"]["widened"] == []

    started = await mirrors.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(state="running", expected_version=1)
    )

    assert started.status_code == 403
    assert "admin token cannot confirm" in started.json()["detail"]
    assert mirrors.stored().state == "stopped"
    assert mirrors.resolver.get_record("cand").test.state == "stopped"
    mirrors.audit.assert_awaited_once()


async def test_starting_a_test_is_confirmed_by_the_signed_in_administrator(console_admin):
    mirrors = console_admin

    asked = await mirrors.client.put(f"{PATH}/cand", json=_body(state="running"))
    wrong = await mirrors.client.put(f"{PATH}/cand", json=_body(state="running", password="guess"))

    # Asking costs no sign-in attempt; a wrong password is refused like a sign-in.
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert "Starting mirror test cand" in asked.json()["detail"]
    assert wrong.status_code == 400
    assert mirrors.rows == {}
    mirrors.audit.assert_not_awaited()

    item = await _start(mirrors)

    assert item["state"] == "running"
    # Saved and applied here, but nothing is copied while mirroring is off.
    assert (item["active"], item["inactive_reason"]) == (False, "mirroring_disabled")
    assert mirrors.resolver.tests_for_model(MODEL, now=datetime.now(UTC)) == (mirrors.stored(),)
    assert _audited(mirrors)["actor"] == AuditActor.admin("u-admin", "127.0.0.1")
    assert _audited(mirrors)["details"]["widened"] == ["start"]
    assert _audited(mirrors)["details"]["state"] == "running"
    assert PASSWORD not in repr(mirrors.audit.await_args_list)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"rate": 0.9}, "rate"),
        ({"store_text": True}, "text"),
        ({"target": {"mode": "route", "model": MODEL, "route_id": "staging"}}, "target"),
        ({"priority": "faithful"}, "priority"),
        ({"caps": {"max_in_flight": 8}}, "caps"),
        ({"filters": {"source": "any"}}, "filters"),
    ],
)
async def test_copying_more_from_a_running_test_is_confirmed(console_admin, change, reason):
    mirrors = console_admin
    await _start(mirrors)
    body = _body(state="running", expected_version=1, **change)

    asked = await mirrors.client.put(f"{PATH}/cand", json=body)

    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert "Widening mirror test cand" in asked.json()["detail"]
    assert mirrors.stored().version == 1

    confirmed = await mirrors.client.put(f"{PATH}/cand", json={**body, "password": PASSWORD})

    assert confirmed.status_code == 200, confirmed.text
    assert _audited(mirrors)["details"]["widened"] == [reason]


async def test_narrowing_or_stopping_a_test_is_never_confirmed(console_admin):
    mirrors = console_admin
    await _start(mirrors, rate=0.5)

    narrowed = await mirrors.client.put(
        f"{PATH}/cand",
        json=_body(
            state="running",
            expected_version=1,
            rate=0.2,
            filters={"exclude_roles": ["free"]},
            caps={"max_in_flight": 2, "daily_budget_usd": 1.0},
        ),
    )
    # A stopped test copies nothing, so editing one is not confirmed either.
    stopped = await mirrors.client.put(
        f"{PATH}/cand", json=_body(state="stopped", expected_version=2, rate=1.0)
    )

    assert narrowed.status_code == 200, narrowed.text
    assert stopped.status_code == 200, stopped.text
    assert [call.kwargs["details"]["widened"] for call in mirrors.audit.await_args_list] == [
        ["start"],
        [],
        [],
    ]
    assert mirrors.stored().state == "stopped"
    assert mirrors.resolver.tests_for_model(MODEL, now=datetime.now(UTC)) == ()


async def test_the_admin_token_stops_a_running_test(mirrors):
    mirrors.seed(_test(state="running"))
    await mirrors.resolver.load_all()

    response = await mirrors.client.post(f"{PATH}/cand/stop", headers=ADMIN_TOKEN)

    assert response.status_code == 200, response.text
    assert (response.json()["state"], response.json()["version"]) == ("stopped", 2)
    assert mirrors.stored().state == "stopped"
    assert mirrors.resolver.tests_for_model(MODEL, now=datetime.now(UTC)) == ()
    assert _audited(mirrors)["action"] == "routing.traffic_mirrors.stop"
    assert _audited(mirrors)["details"] == {"test_id": "cand", "version": 2}

    again = await mirrors.client.post(f"{PATH}/cand/stop", headers=ADMIN_TOKEN)

    assert again.status_code == 200
    assert again.json()["version"] == 2
    mirrors.audit.assert_awaited_once()


async def test_a_stop_that_races_another_save_stops_what_was_saved(mirrors):
    mirrors.seed(_test(state="running", rate=0.1))
    write = mirrors.op_store.compare_and_set_setting.side_effect
    attempts = 0

    async def another_administrator_saves_first(key, expected, value, value_type, updated_by):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            mirrors.seed(_test(state="running", rate=0.05, version=2))
        return await write(key, expected, value, value_type, updated_by)

    mirrors.op_store.compare_and_set_setting.side_effect = another_administrator_saves_first

    response = await mirrors.client.post(f"{PATH}/cand/stop", headers=ADMIN_TOKEN)

    assert response.status_code == 200, response.text
    stopped = mirrors.stored()
    assert (stopped.state, stopped.rate, stopped.version) == ("stopped", 0.05, 3)
    assert attempts == 2


async def test_a_stop_that_keeps_losing_races_gives_up(mirrors):
    mirrors.seed(_test(state="running"))
    mirrors.op_store.compare_and_set_setting.side_effect = None
    mirrors.op_store.compare_and_set_setting.return_value = False

    response = await mirrors.client.post(f"{PATH}/cand/stop", headers=ADMIN_TOKEN)

    assert response.status_code == 409
    assert mirrors.op_store.compare_and_set_setting.await_count == 5
    mirrors.audit.assert_not_awaited()


# -- optimistic saves ---------------------------------------------------------


async def test_a_save_from_a_stale_version_is_refused(mirrors):
    mirrors.seed(_test(version=2))

    exists = await mirrors.client.put(f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body())
    stale = await mirrors.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(expected_version=1)
    )
    gone = await mirrors.client.put(
        f"{PATH}/other", headers=ADMIN_TOKEN, json=_body(expected_version=1)
    )

    assert (exists.status_code, stale.status_code, gone.status_code) == (409, 409, 409)
    assert "already exists" in exists.json()["detail"]
    assert "changed since it was loaded" in stale.json()["detail"]
    assert "was deleted" in gone.json()["detail"]
    assert mirrors.stored().version == 2
    mirrors.op_store.compare_and_set_setting.assert_not_awaited()


async def test_a_save_that_loses_the_write_is_refused(mirrors):
    mirrors.seed(_test())
    await mirrors.resolver.load_all()
    mirrors.op_store.compare_and_set_setting.side_effect = None
    mirrors.op_store.compare_and_set_setting.return_value = False

    response = await mirrors.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(expected_version=1, name="Renamed")
    )

    assert response.status_code == 409
    assert "changed while it was saved" in response.json()["detail"]
    assert mirrors.resolver.get_record("cand").test.name == "Candidate engine"
    mirrors.audit.assert_not_awaited()


async def test_a_write_with_an_unknown_outcome_copies_nothing_until_reloaded(mirrors):
    mirrors.seed(_test(state="running"))
    await mirrors.resolver.load_all()
    mirrors.op_store.compare_and_set_setting.side_effect = ConnectionResetError("lost")

    with pytest.raises(ConnectionResetError):
        await mirrors.client.post(f"{PATH}/cand/stop", headers=ADMIN_TOKEN)

    assert mirrors.resolver.get_record("cand") is None
    assert mirrors.resolver.tests_for_model(MODEL, now=datetime.now(UTC)) == ()


async def test_a_save_keeps_the_salt_expiry_and_creator_it_does_not_change(mirrors):
    created = _test(salt="kept-salt", created_by="first-admin")
    mirrors.seed(created)

    response = await mirrors.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(expected_version=1, rate=0.05)
    )

    assert response.status_code == 200, response.text
    saved = mirrors.stored()
    assert (saved.salt, saved.expires_at, saved.version) == ("kept-salt", created.expires_at, 2)
    assert (saved.created_at, saved.created_by) == (created.created_at, "first-admin")
    assert saved.updated_by == response.json()["updated_by"] != "first-admin"
    assert _audited(mirrors)["details"]["old"]["rate"] == 0.1


@pytest.mark.parametrize(
    ("test_id", "body", "detail"),
    [
        ("Cand", _body(), "test id"),
        ("cand", _body(rate=0), "rate must be above 0"),
        ("cand", _body(rate=1.5), "rate"),
        ("cand", _body(target={"mode": "router", "model": MODEL}), "another model"),
        ("cand", _body(target={"mode": "route", "model": MODEL}), "route_id"),
        ("cand", _body(filters={"include_roles": ["vip"]}), "unknown roles"),
        ("cand", _body(caps={"max_in_flight": 65}), "max_in_flight"),
        ("cand", _body(salt="no spaces"), "salt"),
        ("cand", _body(source_model="chat-a-latest"), "is an alias"),
        (
            "cand",
            _body(state="running", expires_at=(datetime.now(UTC) + timedelta(days=31)).isoformat()),
            "at most 30 days",
        ),
    ],
)
async def test_an_invalid_save_is_refused_before_anything_is_asked(
    console_admin, test_id, body, detail
):
    mirrors = console_admin

    response = await mirrors.client.put(f"{PATH}/{test_id}", json=body)

    assert response.status_code == 400, response.text
    assert detail in response.json()["detail"]
    mirrors.op_store.get_user_by_id.assert_not_awaited()
    assert mirrors.rows == {}


async def test_an_expiry_past_the_range_of_dates_is_refused_and_changes_nothing(mirrors):
    running = _test(state="running")
    mirrors.seed(running)
    await mirrors.resolver.load_all()

    # A stopped save needs no confirmation, so the admin token may send it.
    response = await mirrors.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(expected_version=1, expires_at="9999-12-31T23:00:00-05:00"),
    )

    assert response.status_code == 400, response.text
    assert "expires_at is out of range" in response.json()["detail"]
    assert mirrors.stored() == running
    assert mirrors.resolver.get_record("cand").test == running


async def test_the_number_of_tests_is_bounded(mirrors):
    for index in range(MAX_TESTS):
        mirrors.seed(_test(f"t-{index}"))

    response = await mirrors.client.put(f"{PATH}/one-more", headers=ADMIN_TOKEN, json=_body())

    assert response.status_code == 422
    assert "delete one first" in response.json()["detail"]


async def test_a_source_model_runs_a_bounded_number_of_tests(mirrors):
    for index in range(MAX_RUNNING_PER_SOURCE):
        mirrors.seed(_test(f"t-{index}", state="running"))
    # Neither a stopped nor an expired test counts.
    mirrors.seed(_test("idle"))
    mirrors.seed(_test("old", state="running", expires_at=datetime.now(UTC) - timedelta(days=1)))

    # Refused before any confirmation is asked, so the admin token sees the reason.
    response = await mirrors.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(state="running")
    )

    assert response.status_code == 422
    assert response.json()["detail"] == (
        f"3 tests already copy '{MODEL}' (t-0, t-1, t-2); stop one first"
    )


# -- targets ------------------------------------------------------------------


async def test_a_route_users_never_reach_is_a_target(console_admin):
    item = await _start(console_admin)

    assert item["target_problem"] is None
    assert item["warnings"] == []
    assert item["target_endpoints"] == [f"{MODEL}:candidate"]
    assert item["effective_max_in_flight"] == 4


async def test_the_staging_route_is_a_target_with_its_warnings(console_admin):
    item = await _start(
        console_admin, target={"mode": "route", "model": MODEL, "route_id": "staging"}
    )

    assert item["target_problem"] is None
    assert item["warnings"] == ["new_upstream", "staging_target"]


async def test_another_models_routes_and_an_administrators_router_are_targets(console_admin):
    routes = await _start(console_admin, "lab-routes", target={"mode": "route", "model": LAB})
    router = await _start(console_admin, "lab-router", target={"mode": "router", "model": LAB})

    assert routes["target_endpoints"] == router["target_endpoints"] == [f"{LAB}:lab"]
    assert routes["target_problem"] is router["target_problem"] is None


async def test_what_a_target_warns_about(mirrors, monkeypatch):
    mirrors.store.persist_text = False
    mirrors.route(MODEL, "candidate").config.pricing = {"prompt": "0", "completion": "0"}
    monkeypatch.setattr(
        mirrors.router.endpoint_health_registry,
        "circuit_state",
        lambda endpoint_id: "open" if endpoint_id == f"{MODEL}:candidate" else None,
    )

    response = await mirrors.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(store_text=True)
    )
    unbudgeted = await mirrors.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(expected_version=1, caps={"daily_budget_usd": None}),
    )

    assert response.status_code == 200, response.text
    assert response.json()["warnings"] == ["text_not_stored", "circuit_open", "unpriced_target"]
    # Without a budget, a price of 0 counts against nothing.
    assert unbudgeted.json()["warnings"] == ["circuit_open"]


@pytest.mark.parametrize(
    ("target", "problem"),
    [
        ({"mode": "route", "model": MODEL, "route_id": "off"}, "The target route is disabled"),
        ({"mode": "route", "model": MODEL, "route_id": "hedged"}, "several endpoints"),
        ({"mode": "route", "model": MODEL, "route_id": "primary"}, "already serves users"),
        ({"mode": "route", "model": MODEL, "route_id": "shared-key"}, "shares a provider key"),
        ({"mode": "route", "model": MODEL, "route_id": "engine"}, "shares a provider key"),
        ({"mode": "route", "model": MODEL, "route_id": "nope"}, "has no route 'nope'"),
        ({"mode": "route", "model": OTHER}, "already serves users"),
        ({"mode": "route", "model": "gone"}, "does not exist"),
        ({"mode": "router", "model": OTHER}, "only administrators may use"),
    ],
)
async def test_a_running_test_needs_a_target_that_competes_with_no_users(
    console_admin, target, problem
):
    mirrors = console_admin

    # Refused before any confirmation is asked: no password attempt is spent.
    response = await mirrors.client.put(f"{PATH}/cand", json=_body(state="running", target=target))

    assert response.status_code == 422, response.text
    assert problem in response.json()["detail"]
    mirrors.op_store.get_user_by_id.assert_not_awaited()
    assert mirrors.rows == {}


async def test_a_disabled_provider_is_no_target(mirrors):
    mirrors.disabled_providers.disabled.add("candidate")

    response = await mirrors.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(state="running")
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "The target route's provider is disabled"


async def test_a_model_opened_to_users_is_no_router_target(mirrors):
    mirrors.op_store.list_model_visibility_overrides.return_value = [
        {"model_id": LAB, "required_role": "pro"}
    ]

    response = await mirrors.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(state="running", target={"mode": "router", "model": LAB}),
    )

    assert response.status_code == 422
    assert "only administrators may use" in response.json()["detail"]


async def test_a_model_reserved_for_an_application_serves_users(mirrors, monkeypatch):
    # An application's requests are not held to a reserved model's role, so the
    # administrators' model serves that application's users.
    monkeypatch.setattr(mirror_targets, "reserved_models", lambda: {LAB: frozenset({"agent"})})

    router_target = await mirrors.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(state="running", target={"mode": "router", "model": LAB}),
    )
    route_target = await mirrors.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(state="running", target={"mode": "route", "model": LAB, "route_id": "lab"}),
    )

    assert router_target.status_code == 422
    assert "not one reserved for an application" in router_target.json()["detail"]
    assert route_target.status_code == 422
    assert "already serves users' requests" in route_target.json()["detail"]
    assert mirrors.rows == {}


async def test_shared_capacity_is_accepted_when_asked_for_and_caps_the_copies(console_admin):
    item = await _start(
        console_admin,
        target={"mode": "route", "model": MODEL, "route_id": "shared-key"},
        allow_shared_capacity=True,
        caps={"max_in_flight": 8},
    )

    assert item["target_problem"] is None
    assert (item["caps"]["max_in_flight"], item["effective_max_in_flight"]) == (8, 2)


async def test_a_stopped_test_may_name_a_target_that_is_not_ready(mirrors):
    response = await mirrors.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(target={"mode": "route", "model": MODEL, "route_id": "off"}),
    )

    assert response.status_code == 200, response.text
    assert response.json()["target_problem"] == "The target route is disabled"
    assert response.json()["inactive_reason"] == "stopped"


# -- why a test runs or not ---------------------------------------------------


async def test_the_list_says_why_each_test_copies_nothing(mirrors):
    mirrors.switch_on()
    mirrors.seed(_test("running", state="running"))
    mirrors.seed(_test("idle"))
    mirrors.seed(_test("old", state="running", expires_at=datetime.now(UTC) - timedelta(hours=1)))
    mirrors.seed(
        _test(
            "blocked",
            state="running",
            target=MirrorTarget(mode="route", model=MODEL, route_id="off"),
        )
    )
    await mirrors.resolver.load_all()

    response = await mirrors.client.get(PATH, headers=ADMIN_TOKEN)

    assert response.status_code == 200, response.text
    reasons = {item["test_id"]: item["inactive_reason"] for item in response.json()["tests"]}
    assert reasons == {
        "blocked": "target_unavailable",
        "idle": "stopped",
        "old": "expired",
        "running": None,
    }
    assert [item["active"] for item in response.json()["tests"]] == [False, False, False, True]


async def test_a_stale_snapshot_copies_nothing(mirrors):
    mirrors.switch_on()
    mirrors.seed(_test(state="running"))
    stale = TrafficMirrorResolver(mirrors.op_store)
    mirrors.app.state.services.traffic_mirror_resolver = stale

    response = await mirrors.client.get(PATH, headers=ADMIN_TOKEN)

    assert response.json()["snapshot_fresh"] is False
    assert response.json()["tests"][0]["inactive_reason"] == "snapshot_stale"
    assert response.json()["tests"][0]["applied_here"] is False


async def test_applied_here_says_whether_this_process_runs_the_stored_test(mirrors):
    mirrors.seed(_test())
    await mirrors.resolver.load_all()
    # Another process saved a new version since this one last reloaded.
    mirrors.seed(_test(rate=0.2, version=2))

    stale = (await mirrors.client.get(f"{PATH}/cand", headers=ADMIN_TOKEN)).json()
    await mirrors.resolver.load_all()
    fresh = (await mirrors.client.get(f"{PATH}/cand", headers=ADMIN_TOKEN)).json()

    assert (stale["version"], stale["applied_here"]) == (2, False)
    assert (fresh["version"], fresh["applied_here"]) == (2, True)


async def test_unreadable_tests_are_listed_never_run_and_can_be_deleted(mirrors):
    mirrors.rows[setting_key("broken")] = {
        "key": setting_key("broken"),
        "value": '{"v": 9}',
        "value_type": "json",
        "updated_at": None,
        "updated_by": "someone",
    }
    # A row filed under another test's id.
    stray = encode_test(_test("elsewhere"))
    mirrors.rows[setting_key("misfiled")] = {
        "key": setting_key("misfiled"),
        "value": stray,
        "value_type": "json",
    }

    listed = await mirrors.client.get(PATH, headers=ADMIN_TOKEN)
    read = await mirrors.client.get(f"{PATH}/broken", headers=ADMIN_TOKEN)
    saved = await mirrors.client.put(
        f"{PATH}/broken", headers=ADMIN_TOKEN, json=_body(expected_version=1)
    )
    stopped = await mirrors.client.post(f"{PATH}/misfiled/stop", headers=ADMIN_TOKEN)
    deleted = await mirrors.client.delete(f"{PATH}/broken", headers=ADMIN_TOKEN)

    assert listed.json()["tests"] == []
    assert [entry["test_id"] for entry in listed.json()["unreadable"]] == ["broken", "misfiled"]
    assert "elsewhere" in listed.json()["unreadable"][1]["reason"]
    assert (read.status_code, saved.status_code, stopped.status_code) == (409, 409, 409)
    assert "delete it" in read.json()["detail"]
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert setting_key("broken") not in mirrors.rows


async def test_a_row_no_save_could_have_written_can_still_be_deleted(mirrors):
    # Written by hand, or by another release: listed as unreadable, so the
    # advice to delete it must work.
    for test_id in ("settings", "Not_An_Id"):
        mirrors.rows[setting_key(test_id)] = {
            "key": setting_key(test_id),
            "value": '{"v": 9}',
            "value_type": "json",
        }

    listed = await mirrors.client.get(PATH, headers=ADMIN_TOKEN)
    deleted = [
        await mirrors.client.delete(f"{PATH}/{test_id}", headers=ADMIN_TOKEN)
        for test_id in ("settings", "Not_An_Id")
    ]
    again = await mirrors.client.delete(f"{PATH}/Not_An_Id", headers=ADMIN_TOKEN)

    assert [entry["test_id"] for entry in listed.json()["unreadable"]] == [
        "Not_An_Id",
        "settings",
    ]
    assert [response.json()["deleted"] for response in deleted] == [True, True]
    assert mirrors.rows == {}
    # With its row gone, an id no save could give is unknown again.
    assert again.status_code == 404


async def test_an_unknown_test_is_not_found(mirrors):
    for response in (
        await mirrors.client.get(f"{PATH}/ghost", headers=ADMIN_TOKEN),
        await mirrors.client.post(f"{PATH}/ghost/stop", headers=ADMIN_TOKEN),
        await mirrors.client.get(f"{PATH}/ghost/summary", headers=ADMIN_TOKEN),
        await mirrors.client.get(f"{PATH}/Not_An_Id", headers=ADMIN_TOKEN),
    ):
        assert response.status_code == 404, response.text


# -- delete -------------------------------------------------------------------


async def test_delete_removes_the_test_and_its_results_and_is_idempotent(mirrors):
    mirrors.seed(_test(state="running"))
    await mirrors.resolver.load_all()

    first = await mirrors.client.delete(f"{PATH}/cand", headers=ADMIN_TOKEN)
    second = await mirrors.client.delete(f"{PATH}/cand", headers=ADMIN_TOKEN)

    assert first.json() == {"test_id": "cand", "deleted": True, "results_deleted": True}
    assert second.json() == {"test_id": "cand", "deleted": False, "results_deleted": True}
    assert mirrors.resolver.get_record("cand") is None
    # Each call purges what it can: what one left behind, the next removes.
    assert mirrors.store.delete_test_results.await_count == 2
    mirrors.audit.assert_awaited_once()
    assert _audited(mirrors)["action"] == "routing.traffic_mirrors.delete"
    assert _audited(mirrors)["details"]["old"]["state"] == "running"


async def test_a_delete_whose_results_outlast_it_still_deletes_the_test(mirrors):
    mirrors.seed(_test())
    mirrors.store.delete_test_results.side_effect = asyncpg.QueryCanceledError("slow")

    response = await mirrors.client.delete(f"{PATH}/cand", headers=ADMIN_TOKEN)

    assert response.json() == {"test_id": "cand", "deleted": True, "results_deleted": False}
    assert mirrors.rows == {}


# -- the global settings ------------------------------------------------------


async def test_switching_mirroring_on_is_confirmed_and_off_is_not(console_admin):
    mirrors = console_admin

    asked = await mirrors.client.patch(f"{PATH}/settings", json={"enabled": True})
    on = await mirrors.client.patch(
        f"{PATH}/settings", json={"enabled": True, "password": PASSWORD}
    )

    assert asked.status_code == 403
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert "Turning traffic mirroring on" in asked.json()["detail"]
    assert on.status_code == 200, on.text
    assert on.json()["enabled"] is True
    assert mirrors.rows[MIRRORING_ENABLED_KEY]["value"] == "True"
    assert mirrors.runtime.get_cached(MIRRORING_ENABLED_KEY) == (True, True)
    assert _audited(mirrors)["details"] == {
        "key": MIRRORING_ENABLED_KEY,
        "old_value": False,
        "new_value": True,
        "widened": True,
    }

    mirrors.app.dependency_overrides.clear()
    off = await mirrors.client.patch(
        f"{PATH}/settings", headers=ADMIN_TOKEN, json={"enabled": False}
    )

    assert off.status_code == 200, off.text
    assert off.json()["enabled"] is False
    assert mirrors.runtime.get_cached(MIRRORING_ENABLED_KEY) == (True, False)


async def test_the_admin_token_lowers_a_limit_and_cannot_raise_one(mirrors):
    lowered = await mirrors.client.patch(
        f"{PATH}/settings", headers=ADMIN_TOKEN, json={"max_in_flight": 4, "retention_days": 8}
    )
    raised = await mirrors.client.patch(
        f"{PATH}/settings", headers=ADMIN_TOKEN, json={"max_in_flight": 16}
    )
    unchanged = await mirrors.client.patch(
        f"{PATH}/settings", headers=ADMIN_TOKEN, json={"max_in_flight": 4}
    )

    assert lowered.status_code == 200, lowered.text
    assert lowered.json() == {"enabled": False, "max_in_flight": 4, "retention_days": 8}
    assert raised.status_code == 403
    assert "admin token cannot confirm" in raised.json()["detail"]
    assert unchanged.status_code == 200
    assert (await mirrors.client.get(f"{PATH}/settings", headers=ADMIN_TOKEN)).json() == (
        lowered.json()
    )
    assert mirrors.op_store.compare_and_set_setting.await_count == 2
    assert [call.kwargs["details"]["key"] for call in mirrors.audit.await_args_list] == [
        "traffic_mirror_max_in_flight",
        "traffic_mirror_retention_days",
    ]


async def test_a_setting_lowered_by_someone_else_meanwhile_is_not_raised_back(mirrors):
    mirrors.rows[MAX_IN_FLIGHT_KEY] = {
        "key": MAX_IN_FLIGHT_KEY,
        "value": "16",
        "value_type": "int",
    }
    write = mirrors.op_store.compare_and_set_setting.side_effect

    async def lowered_to_two_first(key, expected, value, value_type, updated_by):
        mirrors.rows[MAX_IN_FLIGHT_KEY] = {**mirrors.rows[MAX_IN_FLIGHT_KEY], "value": "2"}
        return await write(key, expected, value, value_type, updated_by)

    mirrors.op_store.compare_and_set_setting.side_effect = lowered_to_two_first

    # The admin token lowers 16 to 8, which needs no confirmation; written over
    # the 2 another administrator stored meanwhile, it would raise the limit.
    response = await mirrors.client.patch(
        f"{PATH}/settings", headers=ADMIN_TOKEN, json={"max_in_flight": 8}
    )

    assert response.status_code == 409, response.text
    assert "reload" in response.json()["detail"]
    assert mirrors.rows[MAX_IN_FLIGHT_KEY]["value"] == "2"
    mirrors.audit.assert_not_awaited()


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"max_in_flight": 0}, 400),
        ({"max_in_flight": 257}, 400),
        ({"retention_days": 366}, 400),
        ({"enabled": "yes"}, 422),
        ({"max_in_flight": 4.5}, 422),
        ({"surprise": 1}, 422),
    ],
)
async def test_a_setting_out_of_range_is_refused_before_anything_is_asked(
    console_admin, body, status
):
    mirrors = console_admin

    response = await mirrors.client.patch(f"{PATH}/settings", json=body)

    assert response.status_code == status, response.text
    mirrors.op_store.get_user_by_id.assert_not_awaited()
    mirrors.op_store.set_settings.assert_not_awaited()


# -- spend and results --------------------------------------------------------


async def test_each_test_shows_what_its_copies_cost_today(mirrors):
    first, second = _test("first"), _test("second")
    mirrors.seed(first)
    mirrors.seed(second)
    mirrors.store.spend_today.return_value = {"first": DailySpend(Decimal("1.25"), 7)}

    listed = await mirrors.client.get(PATH, headers=ADMIN_TOKEN)

    spend = {item["test_id"]: item["spend_today"] for item in listed.json()["tests"]}
    assert spend == {
        "first": {"cost_usd": 1.25, "mirrored": 7},
        "second": {"cost_usd": 0.0, "mirrored": 0},
    }
    # Copies are counted from each test's creation, not those of an older namesake.
    mirrors.store.spend_today.assert_awaited_once_with(
        {"first": first.created_at, "second": second.created_at}
    )

    mirrors.store.spend_today.side_effect = OSError("database away")
    unknown = await mirrors.client.get(PATH, headers=ADMIN_TOKEN)

    assert unknown.status_code == 200
    assert [item["spend_today"] for item in unknown.json()["tests"]] == [None, None]


def _empty_summary(since: datetime, until: datetime, bucket_seconds: int) -> dict[str, Any]:
    """What the store answers for a window with one bucket and nothing compared."""
    bucket = defaultdict(int, start=since)
    for key in ("primary_latency_p50", "mirror_latency_p50", "primary_ttft_p50", "mirror_ttft_p50"):
        bucket[key] = None
    return _summary(
        defaultdict(lambda: None),
        declines=[{"reason": "in_flight_cap", "count": 3}],
        statuses=[],
        breakdowns={"role": []},
        buckets=[bucket],
        since=since,
        until=until,
        bucket_seconds=bucket_seconds,
    )


async def test_a_summary_is_reused_briefly_and_starts_with_the_test(mirrors):
    test = _test()
    mirrors.seed(test)

    async def summary(test_id, *, since, until, bucket_seconds):
        return _empty_summary(since, until, bucket_seconds)

    mirrors.store.summary.side_effect = summary

    first = await mirrors.client.get(f"{PATH}/cand/summary", headers=ADMIN_TOKEN)
    cached = await mirrors.client.get(f"{PATH}/cand/summary", headers=ADMIN_TOKEN)
    refreshed = await mirrors.client.get(f"{PATH}/cand/summary?refresh=true", headers=ADMIN_TOKEN)
    weekly = await mirrors.client.get(f"{PATH}/cand/summary?hours=168", headers=ADMIN_TOKEN)

    assert first.status_code == 200, first.text
    assert cached.json() == first.json()
    assert mirrors.store.summary.await_count == 3
    body = first.json()
    assert (body["hours"], body["bucket_seconds"]) == (24, 3600)
    assert body["declines"] == [{"reason": "in_flight_cap", "count": 3}]
    assert body["counts"]["sampled"] == 0
    assert body["success"]["ci95_low"] is None
    # The test is an hour old: a day's window starts when it was created.
    assert datetime.fromisoformat(body["since"]) == test.created_at
    assert refreshed.json()["generated_at"] > first.json()["generated_at"]
    assert weekly.json()["bucket_seconds"] == 21600


async def test_a_summary_window_is_one_of_a_few_and_a_slow_one_says_so(mirrors):
    mirrors.seed(_test())
    mirrors.store.summary.side_effect = asyncpg.QueryCanceledError("statement timeout")

    odd = await mirrors.client.get(f"{PATH}/cand/summary?hours=5", headers=ADMIN_TOKEN)
    slow = await mirrors.client.get(f"{PATH}/cand/summary?hours=720", headers=ADMIN_TOKEN)

    assert odd.status_code == 400
    assert slow.status_code == 503
    assert "shorter window" in slow.json()["detail"]


def _sample_row(row_id: int, created_at: datetime, **changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": row_id,
        "created_at": created_at,
        "primary_request_id": f"req-{row_id}",
        "mirror_request_id": f"mir_{row_id}",
        "source_model": MODEL,
        "surface": "chat.completions",
        "stream": True,
        "request_source": "interactive",
        "user_id": "u-1",
        "credential_owner_id": "u-1",
        "role": "free",
        "prompt_chars": 12,
        "decline_reason": None,
        "mirror_mode": "route",
        "mirror_target_model": MODEL,
        "mirror_route_id": "candidate",
        "primary_status_code": 200,
        "primary_latency_ms": 900,
        "primary_response_hash": 11,
        "mirror_status": "ok",
        "mirror_status_code": 200,
        "mirror_latency_ms": 1200,
        "mirror_started_after_ms": 3,
        "mirror_response_hash": 11,
        "prompt": "Hello there!",
        "primary_response": "Hi",
        "mirror_response": "Hi",
        "metadata": {"priority": "lowest"},
    }
    row.update(changes)
    return row


async def test_pairs_are_paged_by_an_opaque_cursor_and_carry_no_text(mirrors):
    test = _test()
    mirrors.seed(test)
    newest = datetime.now(UTC) - timedelta(minutes=5)
    mirrors.store.list_samples.return_value = (
        [{**_sample_row(42, newest), "has_text": True}],
        (newest, 42),
    )

    first = await mirrors.client.get(f"{PATH}/cand/pairs?limit=1", headers=ADMIN_TOKEN)
    cursor = first.json()["next_cursor"]
    second = await mirrors.client.get(
        f"{PATH}/cand/pairs",
        headers=ADMIN_TOKEN,
        params={"cursor": cursor, "outcome": "answers_differ", "hours": 2},
    )

    assert first.status_code == 200, first.text
    (sample,) = first.json()["samples"]
    assert sample["primary"]["latency_ms"] == 900
    assert (sample["mirror"]["status"], sample["mirror"]["started_after_ms"]) == ("ok", 3)
    assert (sample["has_text"], sample["text"]) == (True, None)
    assert sample["answers_identical"] is True
    assert isinstance(cursor, str)
    assert second.status_code == 200, second.text
    kwargs = mirrors.store.list_samples.await_args_list[0].kwargs
    assert (kwargs["since"], kwargs["outcome"], kwargs["limit"], kwargs["before"]) == (
        test.created_at,
        "all",
        1,
        None,
    )
    kwargs = mirrors.store.list_samples.await_args.kwargs
    assert (kwargs["outcome"], kwargs["before"]) == ("answers_differ", (newest, 42))
    # The test is an hour old, so two hours back starts when it was created.
    assert kwargs["since"] == test.created_at


def _cursor(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "query",
    [
        {"outcome": "sideways"},
        {"cursor": "not-a-cursor"},
        # Cursors that decode, but that PostgreSQL could not take.
        {"cursor": _cursor("2026-12-03T12:00:00+00:00|9223372036854775808")},
        {"cursor": _cursor("2026-12-03T12:00:00+00:00|0")},
        {"cursor": _cursor("9999-12-31T23:00:00-05:00|7")},
        {"limit": 0},
        {"limit": 201},
    ],
)
async def test_a_bad_page_request_is_refused(mirrors, query):
    mirrors.seed(_test())

    response = await mirrors.client.get(f"{PATH}/cand/pairs", headers=ADMIN_TOKEN, params=query)

    assert response.status_code in (400, 422), response.text
    mirrors.store.list_samples.assert_not_awaited()


async def test_a_request_id_with_a_null_byte_is_refused(mirrors):
    mirrors.seed(_test())

    response = await mirrors.client.get(
        f"{PATH}/cand/pair", headers=ADMIN_TOKEN, params={"request_id": "req\x00-7"}
    )

    assert response.status_code == 400
    mirrors.store.get_sample.assert_not_awaited()


async def test_one_pair_comes_with_its_text(mirrors):
    test = _test()
    mirrors.seed(test)
    created_at = datetime.now(UTC) - timedelta(minutes=1)
    mirrors.store.get_sample.side_effect = lambda test_id, request_id, *, since: (
        _sample_row(7, created_at, mirror_response="Hello", mirror_response_hash=12)
        if request_id == "req-7"
        else None
    )

    found = await mirrors.client.get(
        f"{PATH}/cand/pair", headers=ADMIN_TOKEN, params={"request_id": "req-7"}
    )
    missing = await mirrors.client.get(
        f"{PATH}/cand/pair", headers=ADMIN_TOKEN, params={"request_id": "req-8"}
    )

    assert found.status_code == 200, found.text
    sample = found.json()
    assert sample["text"] == {
        "prompt": "Hello there!",
        "primary_response": "Hi",
        "mirror_response": "Hello",
    }
    assert sample["answers_identical"] is False
    assert sample["metadata"] == {"priority": "lowest"}
    assert missing.status_code == 404
    assert mirrors.store.get_sample.call_args.kwargs["since"] == test.created_at
