"""Admin endpoints for experiments (``/admin/experiments``).

An experiment runs a sampled share of one model's requests again, in shadow,
with its variant applied. These tests drive the endpoints over a real
``FixedRouter`` and an in-memory settings table. They cover who may start or
widen an experiment (a signed-in administrator who confirms, never
``ADMIN_TOKEN``) and who may stop, narrow or delete one (any administrator,
without confirming). They also cover which variants a running experiment may
name, optimistic saves, the global settings and the result views.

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
from serving.config.experiments import (
    EXPERIMENTS_ENABLED_KEY,
    MAX_EXPERIMENTS,
    MAX_IN_FLIGHT_KEY,
    MAX_RUNNING_PER_SOURCE,
    EngineTarget,
    EngineVariant,
    Experiment,
    ExperimentCaps,
    ExperimentFilters,
    ExperimentResolver,
    PromptEdit,
    PromptVariant,
    decode_experiment,
    encode_experiment,
    setting_key,
)
from serving.config.runtime_settings import RuntimeSettings
from serving.config.settings import settings
from serving.experiments import isolation, variants
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import experiments, reauthentication
from serving.storage.base import SettingsLimitReached
from serving.storage.experiment_store import DailySpend, _summary
from serving.utils import context as req_ctx, password as password_utils
from serving.utils.login_rate_limit import reset_login_rate_limit_state

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

ADMIN_TOKEN = {"Authorization": "Bearer test-admin"}
PASSWORD = "correct-admin-password"
PATH = "/admin/experiments"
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
        raise AssertionError("not dispatched in admin experiments")

    async def stream_chat_completion(self, messages, **params):  # pragma: no cover
        raise AssertionError("not dispatched in admin experiments")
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

    async def insert_setting_within_limits(key, value, value_type, updated_by, limits):
        # One step, as the database's is: no other call runs between the counts and the insert.
        for prefix, most in limits:
            if (
                key.startswith(prefix)
                and sum(1 for other in rows if other.startswith(prefix)) >= most
            ):
                raise SettingsLimitReached(prefix, most)
        if key in rows:
            return False
        put(key, value, value_type, updated_by)
        return True

    async def delete_setting(key):
        return rows.pop(key, None) is not None

    store.get_setting = AsyncMock(side_effect=get_setting)
    store.list_settings = AsyncMock(side_effect=list_settings)
    store.set_settings = AsyncMock(side_effect=set_settings)
    store.compare_and_set_setting = AsyncMock(side_effect=compare_and_set_setting)
    store.insert_setting_within_limits = AsyncMock(side_effect=insert_setting_within_limits)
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
    store.delete_experiment_results = AsyncMock(return_value=True)
    store.summary = AsyncMock()
    store.list_samples = AsyncMock(return_value=([], None))
    store.get_sample = AsyncMock(return_value=None)
    return store


@dataclass
class _Api:
    client: AsyncClient
    app: FastAPI
    rows: dict[str, dict[str, Any]]
    op_store: MagicMock
    router: FixedRouter
    route_states: _RouteStates
    disabled_providers: _DisabledProviders
    resolver: ExperimentResolver
    store: MagicMock
    audit: AsyncMock
    runtime: RuntimeSettings

    def seed(self, experiment: Experiment) -> None:
        """Store *experiment* as another process, or an earlier save, left it."""
        key = setting_key(experiment.experiment_id)
        self.rows[key] = {
            "key": key,
            "value": encode_experiment(experiment),
            "value_type": "json",
            "updated_at": experiment.updated_at,
            "updated_by": experiment.updated_by,
        }

    def stored(self, experiment_id: str = "cand") -> Experiment:
        return decode_experiment(self.rows[setting_key(experiment_id)]["value"])

    def switch_on(self) -> None:
        self.rows[EXPERIMENTS_ENABLED_KEY] = {
            "key": EXPERIMENTS_ENABLED_KEY,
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
async def api(monkeypatch) -> AsyncIterator[_Api]:
    rows: dict[str, dict[str, Any]] = {}
    op_store = _operational_store(rows)
    router = _router()
    route_states, disabled_providers = _RouteStates(), _DisabledProviders()
    router.route_state_resolver = route_states
    router.disabled_provider_resolver = disabled_providers
    resolver = ExperimentResolver(op_store)
    await resolver.load_all()
    store = _results_store()
    runtime = RuntimeSettings(op_store)

    app = FastAPI()
    install_exception_handlers(app)
    app.state.services = AppServices(
        router=router,
        operational_store=op_store,
        runtime_settings=runtime,
        experiment_resolver=resolver,
        experiment_store=store,
    )
    app.include_router(admin_router.router)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    audit = AsyncMock()
    monkeypatch.setattr(experiments, "log_admin_action", audit)
    for name, value in (
        ("login_rate_limit_per_15min", 5),
        ("login_account_rate_limit_per_15min", 50),
        ("login_rate_limit_per_hour_per_ip", 20),
    ):
        monkeypatch.setattr(settings, name, value)
    reset_login_rate_limit_state()
    experiments._SUMMARY_CACHE.clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield _Api(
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
    experiments._SUMMARY_CACHE.clear()
    reset_login_rate_limit_state()


@pytest.fixture
def console_admin(api, monkeypatch) -> _Api:
    """An administrator signed in to the console, session ``sid-1``, with a password."""

    async def console_session(request: Request) -> str:
        request.state.admin_user_id = "u-admin"
        request.state.admin_session_id = "sid-1"
        request.state.audit_actor = AuditActor.admin("u-admin", "127.0.0.1")
        return "admin@example.com"

    api.app.dependency_overrides[verify_admin_access] = console_session
    api.op_store.get_user_by_id = AsyncMock(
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
    return api


def _engine(mode: str, model: str, route_id: str | None = None) -> dict[str, Any]:
    """An engine variant as a save sends it."""
    target: dict[str, Any] = {"mode": mode, "model": model}
    if route_id is not None:
        target["route_id"] = route_id
    return {"kind": "engine", "target": target}


def _prompt(model: str = MODEL, route_id: str | None = "candidate", **edits: Any) -> dict[str, Any]:
    """A prompt variant as a save sends it: a route target, and *edits* (``system``, ``user``)."""
    return {**_engine("route", model, route_id), "kind": "prompt", **edits}


#: The change a prompt variant makes in these tests: "Be concise." after the user's message.
CONCISE = {"at": "end", "text": "Be concise."}


def _body(**changes: Any) -> dict[str, Any]:
    """A save of experiment ``cand``: a tenth of ``chat-a``'s requests to its unweighted candidate."""
    body: dict[str, Any] = {
        "name": "Candidate engine",
        "source_model": MODEL,
        "variant": _engine("route", MODEL, "candidate"),
        "rate": 0.1,
    }
    body.update(changes)
    return body


def _experiment(experiment_id: str = "cand", **changes: Any) -> Experiment:
    """Experiment ``cand`` as ``_body`` saves it, created an hour ago."""
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "experiment_id": experiment_id,
        "name": "Candidate engine",
        "source_model": MODEL,
        "variant": EngineVariant(EngineTarget(mode="route", model=MODEL, route_id="candidate")),
        "rate": 0.1,
        "salt": "salt-1",
        "expires_at": now + timedelta(days=3),
        "created_at": now - timedelta(hours=1),
        "created_by": "u-admin",
        "updated_at": now - timedelta(hours=1),
        "updated_by": "u-admin",
    }
    fields.update(changes)
    return Experiment(**fields)


async def _start(api: _Api, experiment_id: str = "cand", **changes: Any) -> dict[str, Any]:
    """Start a new experiment as the confirmed console administrator."""
    response = await api.client.put(
        f"{PATH}/{experiment_id}", json=_body(state="running", password=PASSWORD, **changes)
    )
    assert response.status_code == 200, response.text
    return response.json()


def _audited(api: _Api) -> dict[str, Any]:
    """The last audit row's arguments."""
    return api.audit.await_args.kwargs


# -- the list and access ------------------------------------------------------


async def test_nothing_is_listed_before_an_experiment_is_saved(api):
    response = await api.client.get(PATH, headers=ADMIN_TOKEN)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["settings"] == {"enabled": False, "max_in_flight": 8, "retention_days": 30}
    assert body["snapshot_fresh"] is True
    assert (body["experiments"], body["unreadable"]) == ([], [])
    assert body["limits"]["max_experiments"] == MAX_EXPERIMENTS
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
        ("GET", f"{PATH}/cand/pair?shadow_request_id=r-1", None),
    ],
)
async def test_every_endpoint_needs_an_administrator(api, method, path, body):
    api.seed(_experiment())

    response = await api.client.request(method, path, json=body)

    assert response.status_code == 401
    api.op_store.compare_and_set_setting.assert_not_awaited()
    api.op_store.delete_setting.assert_not_awaited()
    api.audit.assert_not_awaited()


async def test_the_settings_path_is_not_an_experiment_id(api):
    settings_read = await api.client.get(f"{PATH}/settings", headers=ADMIN_TOKEN)
    saved = await api.client.put(f"{PATH}/settings", headers=ADMIN_TOKEN, json=_body())

    assert settings_read.status_code == 200
    assert settings_read.json()["enabled"] is False
    assert saved.status_code == 400
    assert "not 'settings'" in saved.json()["detail"]
    assert api.rows == {}


# -- confirmation -------------------------------------------------------------


async def test_the_admin_token_saves_a_stopped_experiment_but_cannot_start_it(api):
    created = await api.client.put(f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body())

    assert created.status_code == 200, created.text
    item = created.json()
    assert (item["state"], item["version"]) == ("stopped", 1)
    assert (item["active"], item["inactive_reason"]) == (False, "stopped")
    assert item["applied_here"] is True
    assert item["salt"]
    runs_for = datetime.fromisoformat(item["expires_at"]) - datetime.now(UTC)
    assert timedelta(days=6, hours=23) < runs_for <= timedelta(days=7)
    assert _audited(api)["action"] == "experiments.create"
    assert _audited(api)["target"] == AuditTarget.experiment("cand")
    assert _audited(api)["details"]["widened"] == []

    started = await api.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(state="running", expected_version=1)
    )

    assert started.status_code == 403
    assert "admin token cannot confirm" in started.json()["detail"]
    assert api.stored().state == "stopped"
    assert api.resolver.get_record("cand").experiment.state == "stopped"
    api.audit.assert_awaited_once()


async def test_starting_an_experiment_is_confirmed_by_the_signed_in_administrator(console_admin):
    api = console_admin

    asked = await api.client.put(f"{PATH}/cand", json=_body(state="running"))
    wrong = await api.client.put(f"{PATH}/cand", json=_body(state="running", password="guess"))

    # Asking costs no sign-in attempt; a wrong password is refused like a sign-in.
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert "Starting experiment cand" in asked.json()["detail"]
    assert wrong.status_code == 400
    assert api.rows == {}
    api.audit.assert_not_awaited()

    item = await _start(api)

    assert item["state"] == "running"
    # Saved and applied here, but nothing is copied while experiments are off.
    assert (item["active"], item["inactive_reason"]) == (False, "experiments_disabled")
    assert api.resolver.experiments_for_model(MODEL, now=datetime.now(UTC)) == (api.stored(),)
    assert _audited(api)["actor"] == AuditActor.admin("u-admin", "127.0.0.1")
    assert _audited(api)["details"]["widened"] == ["start"]
    assert _audited(api)["details"]["state"] == "running"
    assert PASSWORD not in repr(api.audit.await_args_list)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"rate": 0.9}, "rate"),
        ({"store_text": True}, "text"),
        ({"variant": _engine("route", MODEL, "staging")}, "variant"),
        # The same target, its shadows asked something else.
        ({"variant": _prompt(user=CONCISE)}, "variant"),
        ({"priority": "faithful"}, "priority"),
        ({"caps": {"max_in_flight": 8}}, "caps"),
        ({"filters": {"source": "any"}}, "filters"),
    ],
)
async def test_copying_more_from_a_running_experiment_is_confirmed(console_admin, change, reason):
    api = console_admin
    await _start(api)
    body = _body(state="running", expected_version=1, **change)

    asked = await api.client.put(f"{PATH}/cand", json=body)

    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert "Widening experiment cand" in asked.json()["detail"]
    assert api.stored().version == 1

    confirmed = await api.client.put(f"{PATH}/cand", json={**body, "password": PASSWORD})

    assert confirmed.status_code == 200, confirmed.text
    assert _audited(api)["details"]["widened"] == [reason]


async def test_running_on_more_surfaces_is_confirmed(console_admin):
    api = console_admin
    item = await _start(api, filters={"surfaces": ["responses", "chat"]})
    body = _body(
        state="running",
        expected_version=1,
        filters={"surfaces": ["chat", "completions", "responses"]},
    )

    asked = await api.client.put(f"{PATH}/cand", json=body)
    confirmed = await api.client.put(f"{PATH}/cand", json={**body, "password": PASSWORD})

    assert item["filters"]["surfaces"] == ["chat", "responses"]
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert confirmed.status_code == 200, confirmed.text
    assert _audited(api)["details"]["widened"] == ["filters"]
    assert _audited(api)["details"]["surfaces"] == ["chat", "completions", "responses"]
    assert _audited(api)["details"]["old"]["surfaces"] == ["chat", "responses"]


async def test_narrowing_or_stopping_an_experiment_is_never_confirmed(console_admin):
    api = console_admin
    await _start(api, rate=0.5)

    narrowed = await api.client.put(
        f"{PATH}/cand",
        json=_body(
            state="running",
            expected_version=1,
            rate=0.2,
            filters={"exclude_roles": ["free"], "surfaces": ["chat"]},
            caps={"max_in_flight": 2, "daily_budget_usd": 1.0},
        ),
    )
    # A stopped experiment copies nothing, so editing one is not confirmed either.
    stopped = await api.client.put(
        f"{PATH}/cand", json=_body(state="stopped", expected_version=2, rate=1.0)
    )

    assert narrowed.status_code == 200, narrowed.text
    assert stopped.status_code == 200, stopped.text
    assert [call.kwargs["details"]["widened"] for call in api.audit.await_args_list] == [
        ["start"],
        [],
        [],
    ]
    assert api.stored().state == "stopped"
    assert api.resolver.experiments_for_model(MODEL, now=datetime.now(UTC)) == ()


async def test_the_admin_token_stops_a_running_experiment(api):
    api.seed(_experiment(state="running"))
    await api.resolver.load_all()

    response = await api.client.post(f"{PATH}/cand/stop", headers=ADMIN_TOKEN)

    assert response.status_code == 200, response.text
    assert (response.json()["state"], response.json()["version"]) == ("stopped", 2)
    assert api.stored().state == "stopped"
    assert api.resolver.experiments_for_model(MODEL, now=datetime.now(UTC)) == ()
    assert _audited(api)["action"] == "experiments.stop"
    assert _audited(api)["details"] == {"experiment_id": "cand", "version": 2}

    again = await api.client.post(f"{PATH}/cand/stop", headers=ADMIN_TOKEN)

    assert again.status_code == 200
    assert again.json()["version"] == 2
    api.audit.assert_awaited_once()


async def test_a_stop_that_races_another_save_stops_what_was_saved(api):
    api.seed(_experiment(state="running", rate=0.1))
    write = api.op_store.compare_and_set_setting.side_effect
    attempts = 0

    async def another_administrator_saves_first(key, expected, value, value_type, updated_by):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            api.seed(_experiment(state="running", rate=0.05, version=2))
        return await write(key, expected, value, value_type, updated_by)

    api.op_store.compare_and_set_setting.side_effect = another_administrator_saves_first

    response = await api.client.post(f"{PATH}/cand/stop", headers=ADMIN_TOKEN)

    assert response.status_code == 200, response.text
    stopped = api.stored()
    assert (stopped.state, stopped.rate, stopped.version) == ("stopped", 0.05, 3)
    assert attempts == 2


async def test_a_stop_that_keeps_losing_races_gives_up(api):
    api.seed(_experiment(state="running"))
    api.op_store.compare_and_set_setting.side_effect = None
    api.op_store.compare_and_set_setting.return_value = False

    response = await api.client.post(f"{PATH}/cand/stop", headers=ADMIN_TOKEN)

    assert response.status_code == 409
    assert api.op_store.compare_and_set_setting.await_count == 5
    api.audit.assert_not_awaited()


# -- optimistic saves ---------------------------------------------------------


async def test_a_save_from_a_stale_version_is_refused(api):
    api.seed(_experiment(version=2))

    exists = await api.client.put(f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body())
    stale = await api.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(expected_version=1)
    )
    gone = await api.client.put(
        f"{PATH}/other", headers=ADMIN_TOKEN, json=_body(expected_version=1)
    )

    assert (exists.status_code, stale.status_code, gone.status_code) == (409, 409, 409)
    assert "already exists" in exists.json()["detail"]
    assert "changed since it was loaded" in stale.json()["detail"]
    assert "was deleted" in gone.json()["detail"]
    assert api.stored().version == 2
    api.op_store.compare_and_set_setting.assert_not_awaited()


async def test_a_save_that_loses_the_write_is_refused(api):
    api.seed(_experiment())
    await api.resolver.load_all()
    api.op_store.compare_and_set_setting.side_effect = None
    api.op_store.compare_and_set_setting.return_value = False

    response = await api.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(expected_version=1, name="Renamed")
    )

    assert response.status_code == 409
    assert "changed while it was saved" in response.json()["detail"]
    assert api.resolver.get_record("cand").experiment.name == "Candidate engine"
    api.audit.assert_not_awaited()


async def test_a_write_with_an_unknown_outcome_copies_nothing_until_reloaded(api):
    api.seed(_experiment(state="running"))
    await api.resolver.load_all()
    api.op_store.compare_and_set_setting.side_effect = ConnectionResetError("lost")

    with pytest.raises(ConnectionResetError):
        await api.client.post(f"{PATH}/cand/stop", headers=ADMIN_TOKEN)

    assert api.resolver.get_record("cand") is None
    assert api.resolver.experiments_for_model(MODEL, now=datetime.now(UTC)) == ()


async def test_a_save_keeps_the_salt_expiry_and_creator_it_does_not_change(api):
    created = _experiment(salt="kept-salt", created_by="first-admin")
    api.seed(created)

    response = await api.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(expected_version=1, rate=0.05)
    )

    assert response.status_code == 200, response.text
    saved = api.stored()
    assert (saved.salt, saved.expires_at, saved.version) == ("kept-salt", created.expires_at, 2)
    assert (saved.created_at, saved.created_by) == (created.created_at, "first-admin")
    assert saved.updated_by == response.json()["updated_by"] != "first-admin"
    assert _audited(api)["details"]["old"]["rate"] == 0.1


@pytest.mark.parametrize(
    ("experiment_id", "body", "detail"),
    [
        ("Cand", _body(), "experiment id"),
        ("cand", _body(rate=0), "rate must be above 0"),
        ("cand", _body(rate=1.5), "rate"),
        ("cand", _body(variant=_engine("router", MODEL)), "another model"),
        ("cand", _body(variant=_engine("route", MODEL)), "route_id"),
        ("cand", _body(filters={"include_roles": ["vip"]}), "unknown roles"),
        ("cand", _body(caps={"max_in_flight": 65}), "max_in_flight"),
        ("cand", _body(filters={"surfaces": []}), "at least one surface"),
        (
            "cand",
            _body(variant=_engine("router", LAB), filters={"surfaces": ["chat", "messages"]}),
            "cannot take requests from: messages",
        ),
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
    console_admin, experiment_id, body, detail
):
    api = console_admin

    response = await api.client.put(f"{PATH}/{experiment_id}", json=body)

    assert response.status_code == 400, response.text
    assert detail in response.json()["detail"]
    api.op_store.get_user_by_id.assert_not_awaited()
    assert api.rows == {}


async def test_an_expiry_past_the_range_of_dates_is_refused_and_changes_nothing(api):
    running = _experiment(state="running")
    api.seed(running)
    await api.resolver.load_all()

    # A stopped save needs no confirmation, so the admin token may send it.
    response = await api.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(expected_version=1, expires_at="9999-12-31T23:00:00-05:00"),
    )

    assert response.status_code == 400, response.text
    assert "expires_at is out of range" in response.json()["detail"]
    assert api.stored() == running
    assert api.resolver.get_record("cand").experiment == running


async def test_the_number_of_experiments_is_bounded(api):
    for index in range(MAX_EXPERIMENTS):
        api.seed(_experiment(f"t-{index}"))

    response = await api.client.put(f"{PATH}/one-more", headers=ADMIN_TOKEN, json=_body())

    assert response.status_code == 422
    assert "delete one first" in response.json()["detail"]


async def test_a_source_model_runs_a_bounded_number_of_experiments(api):
    for index in range(MAX_RUNNING_PER_SOURCE):
        api.seed(_experiment(f"t-{index}", state="running"))
    # Neither a stopped nor an expired experiment counts.
    api.seed(_experiment("idle"))
    api.seed(_experiment("old", state="running", expires_at=datetime.now(UTC) - timedelta(days=1)))

    # Refused before any confirmation is asked, so the admin token sees the reason.
    response = await api.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(state="running")
    )

    assert response.status_code == 422
    assert response.json()["detail"] == (
        f"3 experiments of '{MODEL}' already run (t-0, t-1, t-2); stop one first"
    )


# -- targets ------------------------------------------------------------------


async def test_a_route_users_never_reach_is_a_target(console_admin):
    item = await _start(console_admin)

    assert item["variant_problem"] is None
    assert item["warnings"] == []
    assert item["shadow_endpoints"] == [f"{MODEL}:candidate"]
    assert item["effective_max_in_flight"] == 4


async def test_the_staging_route_is_a_target_with_its_warnings(console_admin):
    item = await _start(console_admin, variant=_engine("route", MODEL, "staging"))

    assert item["variant_problem"] is None
    assert item["warnings"] == ["new_upstream", "staging_target"]


async def test_another_models_routes_and_an_administrators_router_are_targets(console_admin):
    routes = await _start(console_admin, "lab-routes", variant=_engine("route", LAB))
    router = await _start(console_admin, "lab-router", variant=_engine("router", LAB))

    assert routes["shadow_endpoints"] == router["shadow_endpoints"] == [f"{LAB}:lab"]
    assert routes["variant_problem"] is router["variant_problem"] is None


async def test_the_surfaces_a_save_leaves_out_are_every_api_its_variant_serves(console_admin):
    routes = await _start(console_admin, "lab-routes", variant=_engine("route", LAB))
    # The Messages execution calls no router, so a router target serves the rest.
    router = await _start(console_admin, "lab-router", variant=_engine("router", LAB))

    assert routes["filters"]["surfaces"] == ["chat", "completions", "messages", "responses"]
    assert router["filters"]["surfaces"] == ["chat", "completions", "responses"]


async def test_what_a_target_warns_about(api, monkeypatch):
    api.store.persist_text = False
    api.route(MODEL, "candidate").config.pricing = {"prompt": "0", "completion": "0"}
    monkeypatch.setattr(
        api.router.endpoint_health_registry,
        "circuit_state",
        lambda endpoint_id: "open" if endpoint_id == f"{MODEL}:candidate" else None,
    )

    response = await api.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(store_text=True)
    )
    unbudgeted = await api.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(expected_version=1, caps={"daily_budget_usd": None}),
    )

    assert response.status_code == 200, response.text
    assert response.json()["warnings"] == ["text_not_stored", "circuit_open", "unpriced_target"]
    # Without a budget, a price of 0 counts against nothing.
    assert unbudgeted.json()["warnings"] == ["circuit_open"]


@pytest.mark.parametrize(
    ("variant", "problem"),
    [
        (_engine("route", MODEL, "off"), "The target route is disabled"),
        (_engine("route", MODEL, "hedged"), "several endpoints"),
        (_engine("route", MODEL, "primary"), "already serves users"),
        (_engine("route", MODEL, "shared-key"), "shares a provider key"),
        (_engine("route", MODEL, "engine"), "shares a provider key"),
        (_engine("route", MODEL, "nope"), "has no route 'nope'"),
        (_engine("route", OTHER), "already serves users"),
        (_engine("route", "gone"), "does not exist"),
        (_engine("router", OTHER), "only administrators may use"),
    ],
)
async def test_a_running_experiment_needs_a_target_that_competes_with_no_users(
    console_admin, variant, problem
):
    api = console_admin

    # Refused before any confirmation is asked: no password attempt is spent.
    response = await api.client.put(f"{PATH}/cand", json=_body(state="running", variant=variant))

    assert response.status_code == 422, response.text
    assert problem in response.json()["detail"]
    api.op_store.get_user_by_id.assert_not_awaited()
    assert api.rows == {}


async def test_a_disabled_provider_is_no_target(api):
    api.disabled_providers.disabled.add("candidate")

    response = await api.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(state="running")
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "The target route's provider is disabled"


async def test_a_model_opened_to_users_is_no_router_target(api):
    api.op_store.list_model_visibility_overrides.return_value = [
        {"model_id": LAB, "required_role": "pro"}
    ]

    response = await api.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(state="running", variant=_engine("router", LAB)),
    )

    assert response.status_code == 422
    assert "only administrators may use" in response.json()["detail"]


async def test_a_model_reserved_for_an_application_serves_users(api, monkeypatch):
    # An application's requests are not held to a reserved model's role, so the
    # administrators' model serves that application's users.
    monkeypatch.setattr(variants, "reserved_models", lambda: {LAB: frozenset({"agent"})})

    router_target = await api.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(state="running", variant=_engine("router", LAB)),
    )
    route_target = await api.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(state="running", variant=_engine("route", LAB, "lab")),
    )

    assert router_target.status_code == 422
    assert "not one reserved for an application" in router_target.json()["detail"]
    assert route_target.status_code == 422
    assert "already serves users' requests" in route_target.json()["detail"]
    assert api.rows == {}


@pytest.mark.parametrize("users_route", ["primary", "candidate"])
async def test_a_router_target_has_endpoint_ids_of_its_own(console_admin, users_route):
    # Routing keeps health, claims and circuit alerts by endpoint id: a target
    # router whose route had a users' route's id, weighted or not, would act on
    # that route.
    api = console_admin
    api.route(LAB, "lab").config.endpoint_id = f"{MODEL}:{users_route}"

    refused = await api.client.put(
        f"{PATH}/cand", json=_body(state="running", variant=_engine("router", LAB))
    )
    stopped = await api.client.put(f"{PATH}/cand", json=_body(variant=_engine("router", LAB)))
    # One route, run where no router keeps state for it, may share the id.
    route = await _start(api, "lab-route", variant=_engine("route", LAB, "lab"))

    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert f"route 'lab' has the endpoint id '{MODEL}:{users_route}'" in detail
    assert "an endpoint id of its own" in detail
    # A stopped experiment may still be saved, and says what keeps it from running.
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["variant_problem"] == detail
    assert route["variant_problem"] is None


async def test_a_variant_of_an_unknown_kind_is_refused(api):
    response = await api.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(variant={"kind": "request", "target": {"mode": "route", "model": MODEL}}),
    )

    assert response.status_code == 422, response.text
    assert api.rows == {}


async def test_a_prompt_variant_is_saved_and_shown_with_its_change(console_admin):
    api = console_admin
    variant = _prompt(system={"at": "start", "text": "Answer formally."}, user=CONCISE)

    item = await _start(api, variant=variant)

    assert item["variant"] == {
        "kind": "prompt",
        "target": {"mode": "route", "model": MODEL, "route_id": "candidate"},
        "system": {"at": "start", "text": "Answer formally."},
        "user": {"at": "end", "text": "Be concise."},
    }
    assert item["variant_problem"] is None
    assert api.stored().variant == PromptVariant(
        EngineTarget(mode="route", model=MODEL, route_id="candidate"),
        system=PromptEdit(at="start", text="Answer formally."),
        user=PromptEdit(at="end", text="Be concise."),
    )
    # An engine variant is shown as ever, without edits to the prompt.
    engine = await _start(api, "engine-only")
    assert (engine["variant"]["system"], engine["variant"]["user"]) == (None, None)


@pytest.mark.parametrize(
    ("variant", "status", "message"),
    [
        (_prompt(), 400, "adds text to the system prompt"),
        (_prompt(user={"at": "end", "text": " \n "}), 400, "variant.user.text must not be only"),
        (_prompt(user={"at": "end", "text": "x" * 2001}), 400, "at most 2000 characters"),
        (_prompt(system={"at": "middle", "text": "x"}), 422, "start"),
        (_prompt(user={"text": "x"}), 422, "at"),
        ({**_engine("route", MODEL, "candidate"), "user": CONCISE}, 400, "changes no prompt"),
    ],
)
async def test_a_prompt_change_must_add_text_somewhere_known(api, variant, status, message):
    response = await api.client.put(
        f"{PATH}/cand", headers=ADMIN_TOKEN, json=_body(variant=variant)
    )

    assert response.status_code == status, response.text
    assert message in response.text
    assert api.rows == {}


async def test_a_prompt_variant_may_run_on_the_sources_own_routes_sharing_their_capacity(
    console_admin,
):
    api = console_admin
    own = _prompt(route_id=None, user=CONCISE)

    refused = await api.client.put(f"{PATH}/cand", json=_body(state="running", variant=own))
    # An engine variant there would repeat the user's own dispatch.
    same = await api.client.put(
        f"{PATH}/cand", json=_body(state="running", variant=_engine("route", MODEL))
    )
    item = await _start(api, variant=own, allow_shared_capacity=True)

    assert refused.status_code == 422, refused.text
    assert "already serves users" in refused.json()["detail"]
    assert same.status_code == 400, same.text
    assert "needs the route_id" in same.json()["detail"]
    assert item["variant_problem"] is None
    assert item["shadow_endpoints"] == [f"{MODEL}:primary"]


async def test_shared_capacity_is_accepted_when_asked_for_and_caps_the_copies(console_admin):
    item = await _start(
        console_admin,
        variant=_engine("route", MODEL, "shared-key"),
        allow_shared_capacity=True,
        caps={"max_in_flight": 8},
    )

    assert item["variant_problem"] is None
    assert (item["caps"]["max_in_flight"], item["effective_max_in_flight"]) == (8, 2)


async def test_a_stopped_experiment_may_name_a_target_that_is_not_ready(api):
    response = await api.client.put(
        f"{PATH}/cand",
        headers=ADMIN_TOKEN,
        json=_body(variant=_engine("route", MODEL, "off")),
    )

    assert response.status_code == 200, response.text
    assert response.json()["variant_problem"] == "The target route is disabled"
    assert response.json()["inactive_reason"] == "stopped"


# -- why an experiment runs or not ---------------------------------------------------


async def test_the_list_says_why_each_experiment_copies_nothing(api):
    api.switch_on()
    api.seed(_experiment("running", state="running"))
    api.seed(_experiment("idle"))
    api.seed(_experiment("old", state="running", expires_at=datetime.now(UTC) - timedelta(hours=1)))
    api.seed(
        _experiment(
            "blocked",
            state="running",
            variant=EngineVariant(EngineTarget(mode="route", model=MODEL, route_id="off")),
        )
    )
    await api.resolver.load_all()

    response = await api.client.get(PATH, headers=ADMIN_TOKEN)

    assert response.status_code == 200, response.text
    reasons = {
        item["experiment_id"]: item["inactive_reason"] for item in response.json()["experiments"]
    }
    assert reasons == {
        "blocked": "variant_unavailable",
        "idle": "stopped",
        "old": "expired",
        "running": None,
    }
    assert [item["active"] for item in response.json()["experiments"]] == [
        False,
        False,
        False,
        True,
    ]


async def test_a_stale_snapshot_copies_nothing(api):
    api.switch_on()
    api.seed(_experiment(state="running"))
    stale = ExperimentResolver(api.op_store)
    api.app.state.services.experiment_resolver = stale

    response = await api.client.get(PATH, headers=ADMIN_TOKEN)

    assert response.json()["snapshot_fresh"] is False
    assert response.json()["experiments"][0]["inactive_reason"] == "snapshot_stale"
    assert response.json()["experiments"][0]["applied_here"] is False


async def test_applied_here_says_whether_this_process_runs_the_stored_experiment(api):
    api.seed(_experiment())
    await api.resolver.load_all()
    # Another process saved a new version since this one last reloaded.
    api.seed(_experiment(rate=0.2, version=2))

    stale = (await api.client.get(f"{PATH}/cand", headers=ADMIN_TOKEN)).json()
    await api.resolver.load_all()
    fresh = (await api.client.get(f"{PATH}/cand", headers=ADMIN_TOKEN)).json()

    assert (stale["version"], stale["applied_here"]) == (2, False)
    assert (fresh["version"], fresh["applied_here"]) == (2, True)


async def test_each_experiment_shows_the_shadow_writes_its_guards_stopped_here(api):
    api.seed(_experiment())
    api.seed(_experiment(experiment_id="other"))
    await api.resolver.load_all()
    isolation.reset_breaches()
    try:
        with req_ctx.push(**{req_ctx.SHADOW_RUN: "cand"}):
            isolation.breach(isolation.API_LOG)
            isolation.breach(isolation.API_LOG)
            isolation.breach(isolation.SPEND)
        listed = (await api.client.get(PATH, headers=ADMIN_TOKEN)).json()["experiments"]
        one = (await api.client.get(f"{PATH}/cand", headers=ADMIN_TOKEN)).json()
    finally:
        isolation.reset_breaches()

    by_id = {item["experiment_id"]: item for item in listed}
    assert by_id["cand"]["isolation_breaches"] == {"api_log": 2, "spend": 1}
    assert by_id["other"]["isolation_breaches"] == {}
    assert one["isolation_breaches"] == {"api_log": 2, "spend": 1}


async def test_unreadable_experiments_are_listed_never_run_and_can_be_deleted(api):
    api.rows[setting_key("broken")] = {
        "key": setting_key("broken"),
        "value": '{"v": 9}',
        "value_type": "json",
        "updated_at": None,
        "updated_by": "someone",
    }
    # A row filed under another experiment's id.
    stray = encode_experiment(_experiment("elsewhere"))
    api.rows[setting_key("misfiled")] = {
        "key": setting_key("misfiled"),
        "value": stray,
        "value_type": "json",
    }

    listed = await api.client.get(PATH, headers=ADMIN_TOKEN)
    read = await api.client.get(f"{PATH}/broken", headers=ADMIN_TOKEN)
    saved = await api.client.put(
        f"{PATH}/broken", headers=ADMIN_TOKEN, json=_body(expected_version=1)
    )
    stopped = await api.client.post(f"{PATH}/misfiled/stop", headers=ADMIN_TOKEN)
    deleted = await api.client.delete(f"{PATH}/broken", headers=ADMIN_TOKEN)

    assert listed.json()["experiments"] == []
    assert [entry["experiment_id"] for entry in listed.json()["unreadable"]] == [
        "broken",
        "misfiled",
    ]
    assert "elsewhere" in listed.json()["unreadable"][1]["reason"]
    assert (read.status_code, saved.status_code, stopped.status_code) == (409, 409, 409)
    assert "delete it" in read.json()["detail"]
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert setting_key("broken") not in api.rows


async def test_a_row_no_save_could_have_written_can_still_be_deleted(api):
    # Written by hand, or by another release: listed as unreadable, so the
    # advice to delete it must work.
    for experiment_id in ("settings", "Not_An_Id"):
        api.rows[setting_key(experiment_id)] = {
            "key": setting_key(experiment_id),
            "value": '{"v": 9}',
            "value_type": "json",
        }

    listed = await api.client.get(PATH, headers=ADMIN_TOKEN)
    deleted = [
        await api.client.delete(f"{PATH}/{experiment_id}", headers=ADMIN_TOKEN)
        for experiment_id in ("settings", "Not_An_Id")
    ]
    again = await api.client.delete(f"{PATH}/Not_An_Id", headers=ADMIN_TOKEN)

    assert [entry["experiment_id"] for entry in listed.json()["unreadable"]] == [
        "Not_An_Id",
        "settings",
    ]
    assert [response.json()["deleted"] for response in deleted] == [True, True]
    assert api.rows == {}
    # With its row gone, an id no save could give is unknown again.
    assert again.status_code == 404


async def test_an_unknown_experiment_is_not_found(api):
    for response in (
        await api.client.get(f"{PATH}/ghost", headers=ADMIN_TOKEN),
        await api.client.post(f"{PATH}/ghost/stop", headers=ADMIN_TOKEN),
        await api.client.get(f"{PATH}/ghost/summary", headers=ADMIN_TOKEN),
        await api.client.get(f"{PATH}/Not_An_Id", headers=ADMIN_TOKEN),
    ):
        assert response.status_code == 404, response.text


# -- delete -------------------------------------------------------------------


async def test_delete_removes_the_experiment_and_its_results_and_is_idempotent(api):
    api.seed(_experiment(state="running"))
    await api.resolver.load_all()

    first = await api.client.delete(f"{PATH}/cand", headers=ADMIN_TOKEN)
    second = await api.client.delete(f"{PATH}/cand", headers=ADMIN_TOKEN)

    assert first.json() == {"experiment_id": "cand", "deleted": True, "results_deleted": True}
    assert second.json() == {"experiment_id": "cand", "deleted": False, "results_deleted": True}
    assert api.resolver.get_record("cand") is None
    # Each call purges what it can: what one left behind, the next removes.
    assert api.store.delete_experiment_results.await_count == 2
    api.audit.assert_awaited_once()
    assert _audited(api)["action"] == "experiments.delete"
    assert _audited(api)["details"]["old"]["state"] == "running"


async def test_a_delete_whose_results_outlast_it_still_deletes_the_experiment(api):
    api.seed(_experiment())
    api.store.delete_experiment_results.side_effect = asyncpg.QueryCanceledError("slow")

    response = await api.client.delete(f"{PATH}/cand", headers=ADMIN_TOKEN)

    assert response.json() == {"experiment_id": "cand", "deleted": True, "results_deleted": False}
    assert api.rows == {}


# -- the global settings ------------------------------------------------------


async def test_turning_experiments_on_is_confirmed_and_off_is_not(console_admin):
    api = console_admin

    asked = await api.client.patch(f"{PATH}/settings", json={"enabled": True})
    on = await api.client.patch(f"{PATH}/settings", json={"enabled": True, "password": PASSWORD})

    assert asked.status_code == 403
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert "Turning experiments on" in asked.json()["detail"]
    assert on.status_code == 200, on.text
    assert on.json()["enabled"] is True
    assert api.rows[EXPERIMENTS_ENABLED_KEY]["value"] == "True"
    assert api.runtime.get_cached(EXPERIMENTS_ENABLED_KEY) == (True, True)
    assert _audited(api)["details"] == {
        "key": EXPERIMENTS_ENABLED_KEY,
        "old_value": False,
        "new_value": True,
        "widened": True,
    }

    api.app.dependency_overrides.clear()
    off = await api.client.patch(f"{PATH}/settings", headers=ADMIN_TOKEN, json={"enabled": False})

    assert off.status_code == 200, off.text
    assert off.json()["enabled"] is False
    assert api.runtime.get_cached(EXPERIMENTS_ENABLED_KEY) == (True, False)


async def test_the_admin_token_lowers_a_limit_and_cannot_raise_one(api):
    lowered = await api.client.patch(
        f"{PATH}/settings", headers=ADMIN_TOKEN, json={"max_in_flight": 4, "retention_days": 8}
    )
    raised = await api.client.patch(
        f"{PATH}/settings", headers=ADMIN_TOKEN, json={"max_in_flight": 16}
    )
    unchanged = await api.client.patch(
        f"{PATH}/settings", headers=ADMIN_TOKEN, json={"max_in_flight": 4}
    )

    assert lowered.status_code == 200, lowered.text
    assert lowered.json() == {"enabled": False, "max_in_flight": 4, "retention_days": 8}
    assert raised.status_code == 403
    assert "admin token cannot confirm" in raised.json()["detail"]
    assert unchanged.status_code == 200
    assert (await api.client.get(f"{PATH}/settings", headers=ADMIN_TOKEN)).json() == (
        lowered.json()
    )
    assert api.op_store.compare_and_set_setting.await_count == 2
    assert [call.kwargs["details"]["key"] for call in api.audit.await_args_list] == [
        "experiments_max_in_flight",
        "experiments_retention_days",
    ]


async def test_a_setting_lowered_by_someone_else_meanwhile_is_not_raised_back(api):
    api.rows[MAX_IN_FLIGHT_KEY] = {
        "key": MAX_IN_FLIGHT_KEY,
        "value": "16",
        "value_type": "int",
    }
    write = api.op_store.compare_and_set_setting.side_effect

    async def lowered_to_two_first(key, expected, value, value_type, updated_by):
        api.rows[MAX_IN_FLIGHT_KEY] = {**api.rows[MAX_IN_FLIGHT_KEY], "value": "2"}
        return await write(key, expected, value, value_type, updated_by)

    api.op_store.compare_and_set_setting.side_effect = lowered_to_two_first

    # The admin token lowers 16 to 8, which needs no confirmation; written over
    # the 2 another administrator stored meanwhile, it would raise the limit.
    response = await api.client.patch(
        f"{PATH}/settings", headers=ADMIN_TOKEN, json={"max_in_flight": 8}
    )

    assert response.status_code == 409, response.text
    assert "reload" in response.json()["detail"]
    assert api.rows[MAX_IN_FLIGHT_KEY]["value"] == "2"
    api.audit.assert_not_awaited()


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
    api = console_admin

    response = await api.client.patch(f"{PATH}/settings", json=body)

    assert response.status_code == status, response.text
    api.op_store.get_user_by_id.assert_not_awaited()
    api.op_store.set_settings.assert_not_awaited()


# -- spend and results --------------------------------------------------------


async def test_each_experiment_shows_what_its_copies_cost_today(api):
    first, second = _experiment("first"), _experiment("second")
    api.seed(first)
    api.seed(second)
    api.store.spend_today.return_value = {"first": DailySpend(Decimal("1.25"), 7)}

    listed = await api.client.get(PATH, headers=ADMIN_TOKEN)

    spend = {item["experiment_id"]: item["spend_today"] for item in listed.json()["experiments"]}
    assert spend == {
        "first": {"cost_usd": 1.25, "copied": 7},
        "second": {"cost_usd": 0.0, "copied": 0},
    }
    # Copies are counted from each experiment's creation, not those of an older namesake.
    api.store.spend_today.assert_awaited_once_with(
        {"first": first.created_at, "second": second.created_at}
    )

    api.store.spend_today.side_effect = OSError("database away")
    unknown = await api.client.get(PATH, headers=ADMIN_TOKEN)

    assert unknown.status_code == 200
    assert [item["spend_today"] for item in unknown.json()["experiments"]] == [None, None]


def _empty_summary(since: datetime, until: datetime, bucket_seconds: int) -> dict[str, Any]:
    """What the store answers for a window with one bucket and nothing compared."""
    bucket = defaultdict(int, start=since)
    for key in ("primary_latency_p50", "shadow_latency_p50", "primary_ttft_p50", "shadow_ttft_p50"):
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
        versions=[{"version": 1, "samples": 0, "first_at": since, "last_at": since}],
    )


async def test_a_summary_is_reused_briefly_and_starts_with_the_experiment(api):
    experiment = _experiment()
    api.seed(experiment)

    async def summary(experiment_id, *, since, until, bucket_seconds, version):
        return _empty_summary(since, until, bucket_seconds)

    api.store.summary.side_effect = summary

    first = await api.client.get(f"{PATH}/cand/summary", headers=ADMIN_TOKEN)
    cached = await api.client.get(f"{PATH}/cand/summary", headers=ADMIN_TOKEN)
    refreshed = await api.client.get(f"{PATH}/cand/summary?refresh=true", headers=ADMIN_TOKEN)
    weekly = await api.client.get(f"{PATH}/cand/summary?hours=168", headers=ADMIN_TOKEN)

    assert first.status_code == 200, first.text
    assert cached.json() == first.json()
    assert api.store.summary.await_count == 3
    body = first.json()
    assert (body["hours"], body["bucket_seconds"]) == (24, 3600)
    assert body["declines"] == [{"reason": "in_flight_cap", "count": 3}]
    assert body["counts"]["sampled"] == 0
    assert body["success"]["ci95_low"] is None
    # The experiment is an hour old: a day's window starts when it was created.
    assert datetime.fromisoformat(body["since"]) == experiment.created_at
    assert refreshed.json()["generated_at"] > first.json()["generated_at"]
    assert weekly.json()["bucket_seconds"] == 21600


async def test_results_can_be_read_for_one_version(api):
    api.seed(_experiment(version=3))

    async def summary(experiment_id, *, since, until, bucket_seconds, version):
        return {**_empty_summary(since, until, bucket_seconds), "version": version}

    api.store.summary.side_effect = summary

    every = await api.client.get(f"{PATH}/cand/summary", headers=ADMIN_TOKEN)
    third = await api.client.get(f"{PATH}/cand/summary?version=3", headers=ADMIN_TOKEN)
    pairs = await api.client.get(f"{PATH}/cand/pairs?version=3", headers=ADMIN_TOKEN)
    bad = await api.client.get(f"{PATH}/cand/summary?version=0", headers=ADMIN_TOKEN)

    assert (every.json()["version"], third.json()["version"]) == (None, 3)
    # Each version is a summary of its own, not the cached one of every version.
    assert [call.kwargs["version"] for call in api.store.summary.await_args_list] == [None, 3]
    assert third.json()["versions"] == [
        {
            "version": 1,
            "samples": 0,
            "first_at": every.json()["since"],
            "last_at": every.json()["since"],
        }
    ]
    assert pairs.status_code == 200, pairs.text
    assert api.store.list_samples.await_args.kwargs["version"] == 3
    assert bad.status_code == 422


async def test_a_summary_window_is_one_of_a_few_and_a_slow_one_says_so(api):
    api.seed(_experiment())
    api.store.summary.side_effect = asyncpg.QueryCanceledError("statement timeout")

    odd = await api.client.get(f"{PATH}/cand/summary?hours=5", headers=ADMIN_TOKEN)
    slow = await api.client.get(f"{PATH}/cand/summary?hours=720", headers=ADMIN_TOKEN)

    assert odd.status_code == 400
    assert slow.status_code == 503
    assert "shorter window" in slow.json()["detail"]


def _sample_row(row_id: int, created_at: datetime, **changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": row_id,
        "created_at": created_at,
        "experiment_version": 1,
        "variant_kind": "engine",
        "shadow_request_id": f"shd_{row_id}",
        "primary_request_id": f"req-{row_id}",
        "source_model": MODEL,
        "surface": "chat",
        "stream": True,
        "request_source": "interactive",
        "user_id": "u-1",
        "credential_owner_id": "u-1",
        "role": "free",
        "prompt_chars": 12,
        "decline_reason": None,
        "target_mode": "route",
        "target_model": MODEL,
        "target_route_id": "candidate",
        "primary_status_code": 200,
        "primary_latency_ms": 900,
        "primary_response_hash": 11,
        "shadow_status": "ok",
        "shadow_status_code": 200,
        "shadow_latency_ms": 1200,
        "shadow_started_after_ms": 3,
        "shadow_response_hash": 11,
        "prompt": "Hello there!",
        "primary_response": "Hi",
        "shadow_response": "Hi",
        "metadata": {"priority": "lowest"},
    }
    row.update(changes)
    return row


async def test_pairs_are_paged_by_an_opaque_cursor_and_carry_no_text(api):
    experiment = _experiment()
    api.seed(experiment)
    newest = datetime.now(UTC) - timedelta(minutes=5)
    api.store.list_samples.return_value = (
        [{**_sample_row(42, newest), "has_text": True}],
        (newest, 42),
    )

    first = await api.client.get(f"{PATH}/cand/pairs?limit=1", headers=ADMIN_TOKEN)
    cursor = first.json()["next_cursor"]
    second = await api.client.get(
        f"{PATH}/cand/pairs",
        headers=ADMIN_TOKEN,
        params={"cursor": cursor, "outcome": "answers_differ", "hours": 2},
    )

    assert first.status_code == 200, first.text
    (sample,) = first.json()["samples"]
    assert sample["primary"]["latency_ms"] == 900
    assert (sample["shadow"]["status"], sample["shadow"]["started_after_ms"]) == ("ok", 3)
    assert (sample["has_text"], sample["text"]) == (True, None)
    assert sample["answers_identical"] is True
    assert isinstance(cursor, str)
    assert second.status_code == 200, second.text
    kwargs = api.store.list_samples.await_args_list[0].kwargs
    assert (kwargs["since"], kwargs["outcome"], kwargs["limit"], kwargs["before"]) == (
        experiment.created_at,
        "all",
        1,
        None,
    )
    kwargs = api.store.list_samples.await_args.kwargs
    assert (kwargs["outcome"], kwargs["before"]) == ("answers_differ", (newest, 42))
    # The experiment is an hour old, so two hours back starts when it was created.
    assert kwargs["since"] == experiment.created_at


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
async def test_a_bad_page_request_is_refused(api, query):
    api.seed(_experiment())

    response = await api.client.get(f"{PATH}/cand/pairs", headers=ADMIN_TOKEN, params=query)

    assert response.status_code in (400, 422), response.text
    api.store.list_samples.assert_not_awaited()


async def test_a_shadow_request_id_with_a_null_byte_is_refused(api):
    api.seed(_experiment())

    response = await api.client.get(
        f"{PATH}/cand/pair", headers=ADMIN_TOKEN, params={"shadow_request_id": "shd\x00_7"}
    )

    assert response.status_code == 400
    api.store.get_sample.assert_not_awaited()


async def test_one_pair_comes_with_its_text(api):
    experiment = _experiment()
    api.seed(experiment)
    created_at = datetime.now(UTC) - timedelta(minutes=1)
    api.store.get_sample.side_effect = lambda experiment_id, shadow_request_id, *, since: (
        _sample_row(7, created_at, shadow_response="Hello", shadow_response_hash=12)
        if shadow_request_id == "shd_7"
        else None
    )

    found = await api.client.get(
        f"{PATH}/cand/pair", headers=ADMIN_TOKEN, params={"shadow_request_id": "shd_7"}
    )
    missing = await api.client.get(
        f"{PATH}/cand/pair", headers=ADMIN_TOKEN, params={"shadow_request_id": "shd_8"}
    )

    assert found.status_code == 200, found.text
    sample = found.json()
    assert sample["text"] == {
        "prompt": "Hello there!",
        "primary_response": "Hi",
        "shadow_response": "Hello",
    }
    assert sample["answers_identical"] is False
    assert sample["metadata"] == {"priority": "lowest"}
    assert (sample["shadow_request_id"], sample["primary_request_id"]) == ("shd_7", "req-7")
    assert (sample["experiment_version"], sample["variant_kind"]) == (1, "engine")
    assert missing.status_code == 404
    assert api.store.get_sample.call_args.kwargs["since"] == experiment.created_at


# -- research experiments -----------------------------------------------------


def _research(**changes: Any) -> Experiment:
    """Research experiment ``oe-study`` as the research platform proposed it: stopped."""
    fields: dict[str, Any] = {
        "variant": EngineVariant(EngineTarget(mode="route", model=LAB, route_id="lab")),
        "filters": ExperimentFilters(research_consent_only=True),
        "caps": ExperimentCaps(max_in_flight=2, daily_requests=500),
        "created_by": "research:openeval-1",
        "updated_by": "research:openeval-1",
    }
    fields.update(changes)
    return _experiment("oe-study", **fields)


def _research_body(**changes: Any) -> dict[str, Any]:
    """An administrator's save of ``oe-study`` that keeps the research policy."""
    body = _body(
        expected_version=1,
        variant=_engine("route", LAB, "lab"),
        filters={"research_consent_only": True},
        caps={"max_in_flight": 2, "daily_requests": 500},
    )
    body.update(changes)
    return body


async def test_an_administrator_creates_no_research_experiment(console_admin):
    response = await console_admin.client.put(
        f"{PATH}/oe-new", json=_research_body(expected_version=None)
    )

    assert response.status_code == 400
    assert "'oe-'" in response.json()["detail"]
    assert setting_key("oe-new") not in console_admin.rows


async def test_an_administrator_starts_a_research_experiment_that_keeps_its_policy(console_admin):
    console_admin.seed(_research())

    response = await console_admin.client.put(
        f"{PATH}/oe-study", json=_research_body(state="running", password=PASSWORD)
    )

    assert response.status_code == 200, response.text
    stored = console_admin.stored("oe-study")
    assert stored.state == "running"
    assert stored.filters.research_consent_only is True
    assert (stored.created_by, stored.updated_by) == ("research:openeval-1", "admin@example.com")
    assert _audited(console_admin)["details"]["widened"] == ["start"]


@pytest.mark.parametrize(
    "changes",
    [
        {"filters": {"research_consent_only": False}},
        {"store_text": True},
        {"allow_shared_capacity": True},
        {"priority": "faithful"},
        {"variant": _engine("route", LAB)},
        {"caps": {"max_in_flight": 2, "daily_requests": None}},
    ],
)
async def test_no_save_of_a_research_experiment_breaks_its_policy(console_admin, changes):
    console_admin.seed(_research())

    response = await console_admin.client.put(
        f"{PATH}/oe-study", json=_research_body(**changes, state="running", password=PASSWORD)
    )

    assert response.status_code == 422, response.text
    assert "research policy" in response.json()["detail"]
    assert console_admin.stored("oe-study").state == "stopped"


async def test_an_administrator_starts_a_research_prompt_experiment_as_proposed(console_admin):
    change = PromptVariant(
        EngineTarget(mode="route", model=LAB, route_id="lab"),
        user=PromptEdit(at="end", text="Be concise."),
    )
    console_admin.seed(_research(variant=change))

    response = await console_admin.client.put(
        f"{PATH}/oe-study",
        json=_research_body(
            variant=_prompt(LAB, "lab", user=CONCISE), state="running", password=PASSWORD
        ),
    )

    assert response.status_code == 200, response.text
    assert console_admin.stored("oe-study").variant == change
    assert response.json()["variant"]["user"] == CONCISE


async def test_an_administrator_stops_and_deletes_a_research_experiment(api):
    api.seed(_research(state="running"))

    stopped = await api.client.post(f"{PATH}/oe-study/stop", headers=ADMIN_TOKEN)
    deleted = await api.client.delete(f"{PATH}/oe-study", headers=ADMIN_TOKEN)

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["state"] == "stopped"
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
