"""The research API (``/internal/research``), which the research platform calls.

The research platform proposes experiments and reads their metrics; it never
starts one. These tests drive the endpoints over a real ``FixedRouter`` and an
in-memory settings table, with the research platform's credential configured
as a deployment configures it. They cover:

- that only that credential is accepted, and only research experiments
  (``oe-``) are acted on;
- that a proposal is always stored stopped, with the research policy's fields
  set and an administrator's filters kept, and is refused while the stored
  experiment runs, while the deployment asks no research consent, and past
  the research platform's share of experiments;
- that a proposal may add text to its shadows' prompts, stored as a prompt
  variant under the same policy, and reads back what it adds;
- that stopping and deleting work as in Admin, audited as a service;
- that what the platform reads is an allowlist: sentinel values in every
  field it must not see appear nowhere in what it gets;
- that it learns no sample's time finer than the minute: not from a sample,
  a summary, or the cursor that pages through samples, which is sealed; nor
  from a sample's id or the order of a minute's samples, which follow a keyed
  hash rather than the time or the row id.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.config import app_config
from serving.config.experiments import (
    MAX_EXPERIMENTS,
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
from serving.config.settings import get_settings
from serving.experiments.research_policy import MAX_RESEARCH_EXPERIMENTS
from serving.schemas_admin import (
    ExperimentCapsSpec,
    ExperimentFiltersSpec,
    ExperimentItem,
    ExperimentPrimaryArm,
    ExperimentPromptEditSpec,
    ExperimentSample,
    ExperimentSampleText,
    ExperimentShadowArm,
    ExperimentSpend,
    ExperimentTargetSpec,
    ExperimentVariantSpec,
)
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import experiment_control as control, research, research_auth
from serving.servers.routers.research_schemas import (
    ResearchExperiment,
    ResearchPrimaryArm,
    ResearchPromptEditView,
    ResearchPromptView,
    ResearchSample,
    ResearchShadowArm,
    ResearchSummary,
    ResearchTargetCandidate,
    ResearchUser,
    project_experiment,
    project_sample,
)
from serving.storage.base import SettingsLimitReached
from serving.storage.experiment_store import MAX_MINUTE_SAMPLES, MinuteSampleLimitReached

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

TOKEN = "oer_synthetic_research_token_0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
JWT_SECRET = "synthetic-jwt-secret-for-research-tests-0123456789"
BASE = "/internal/research"
#: The model users reach, whose requests research experiments copy.
MODEL = "chat-a"
#: The model an administrator registered for a researcher's endpoint: admin-only.
LAB = "research-lab"
#: An embedding model users reach, which no research experiment copies.
EMBED = "embed-a"
#: Every value the research platform must never receive. Each appears in some
#: field of what the gateway stores or measures.
SENTINELS = {
    "salt": "SENTINEL-SALT",
    "include_role": "sentinel-role-included",
    "exclude_role": "sentinel-role-excluded",
    "exclude_user": "SENTINEL-EXCLUDED-USER",
    "exclude_project": "SENTINEL-EXCLUDED-PROJECT",
    "exclude_organization": "SENTINEL-EXCLUDED-ORG",
    "admin": "sentinel-admin@example.org",
    "endpoint": "SENTINEL-ENDPOINT",
    "primary_endpoint": "SENTINEL-PRIMARY-ENDPOINT",
    "shadow_endpoint": "SENTINEL-SHADOW-ENDPOINT",
    "breach": "sentinel_breach_kind",
    "user": "SENTINEL-USER-ID",
    "owner": "SENTINEL-CREDENTIAL-OWNER",
    "role": "sentinel-role-of-caller",
    "primary_request": "SENTINEL-PRIMARY-REQUEST",
    "shadow_request": "SENTINEL-SHADOW-REQUEST",
    "served": "SENTINEL-SERVED-MODEL",
    "error": "SENTINEL-ERROR-TEXT",
    "prompt": "SENTINEL-PROMPT-TEXT",
    "answer": "SENTINEL-ANSWER-TEXT",
    "shadow_answer": "SENTINEL-SHADOW-ANSWER",
    "metadata": "SENTINEL-METADATA",
    # A sample's row id in the results: a table-wide sequence.
    "row_id": "918273645",
}


def _leaks(payload: Any) -> list[str]:
    text = json.dumps(payload, default=str)
    return sorted(name for name, value in SENTINELS.items() if value in text)


class _StubRoute(BaseAdapter):
    """A route that is never dispatched: these endpoints read only its configuration."""

    def __init__(
        self,
        name: str,
        *,
        model_id: str = MODEL,
        base_url: str | None = None,
        api_key: str | None = None,
        model_type: str = "chat",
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
                pricing={"prompt": "1", "completion": "2"},
                model_type=model_type,
            )
        )

    async def chat_completion(self, messages, **params):  # pragma: no cover - never dispatched
        raise AssertionError("not dispatched by the research API")

    async def stream_chat_completion(self, messages, **params):  # pragma: no cover
        raise AssertionError("not dispatched by the research API")
        yield


def _router() -> FixedRouter:
    router = FixedRouter()
    router.register_route(
        MODEL,
        [
            (_StubRoute("primary"), 1.0),
            # Weight 0 with a key of its own: a route users never reach.
            (_StubRoute("candidate"), 0.0),
            # Weight 0, but the primary's key: it competes with users' requests.
            (_StubRoute("shared-key", api_key="sk-primary"), 0.0),
        ],
    )
    router.register_route(
        LAB,
        [(_StubRoute("lab", model_id=LAB, base_url="https://lab.example.edu:8443/v1"), 1.0)],
        required_role="admin",
    )
    router.register_route(
        EMBED, [(_StubRoute("embed", model_id=EMBED, model_type="embedding"), 1.0)]
    )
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
    store.compare_and_set_setting = AsyncMock(side_effect=compare_and_set_setting)
    store.insert_setting_within_limits = AsyncMock(side_effect=insert_setting_within_limits)
    store.delete_setting = AsyncMock(side_effect=delete_setting)
    store.list_model_visibility_overrides = AsyncMock(return_value=[])
    store.get_user_by_id = AsyncMock(return_value=None)
    return store


def _summary() -> dict[str, Any]:
    """A summary as the results store reads it, with an endpoint in each endpoint breakdown."""
    now = datetime.now(UTC)
    arm = {"n": 3, "mean": 1.0, "p50": 1.0, "p90": 2.0, "p99": 3.0}
    delta = {"n": 3, "mean": 0.5, "median": 0.5, "ci95_low": 0.1, "ci95_high": 0.9}
    row = {
        "samples": 3,
        "both_ok": 2,
        "primary_failed": 0,
        "shadow_failed": 1,
        "declined": 0,
        "latency_delta_ms": 12.0,
        "ttft_delta_ms": 3.0,
    }
    return {
        "since": now - timedelta(hours=24),
        "until": now,
        "bucket_seconds": 3600,
        "version": None,
        "versions": [{"version": 1, "samples": 3, "first_at": now, "last_at": now}],
        "counts": {
            "sampled": 3,
            "declined": 0,
            "copied": 3,
            "primary_missing": 0,
            "shadow_missing": 0,
        },
        "outcomes": {
            "both_ok": 2,
            "primary_ok_shadow_failed": 1,
            "primary_failed_shadow_ok": 0,
            "both_failed": 0,
            "aborted": 0,
        },
        "success": {
            "n": 3,
            "primary_rate": 1.0,
            "shadow_rate": 0.67,
            "delta": -0.33,
            "ci95_low": -0.9,
            "ci95_high": 0.2,
        },
        "metrics": {"latency_ms": {"primary": arm, "shadow": arm, "delta": delta}},
        "answers": {"compared": 2, "identical": 1, "finish_reasons_differ": 0},
        "cost": {"shadow_usd": 0.01, "primary_usd": 0.02},
        "declines": [{"reason": "capped", "count": 1}],
        "shadow_statuses": [{"status": "error", "error_class": "upstream_timeout", "count": 1}],
        "breakdowns": {
            "surface": [{"key": "chat", **row}],
            "stream": [{"key": "stream", **row}],
            "primary_endpoint": [{"key": SENTINELS["primary_endpoint"], **row}],
            "shadow_endpoint": [{"key": SENTINELS["shadow_endpoint"], **row}],
        },
        "buckets": [
            {
                "start": now,
                "samples": 3,
                "declined": 0,
                "shadow_ok": 2,
                "shadow_failed": 1,
                "primary_failed": 0,
                "both_ok": 2,
                "primary_latency_p50": 10.0,
                "shadow_latency_p50": 20.0,
                "primary_ttft_p50": 1.0,
                "shadow_ttft_p50": 2.0,
            }
        ],
    }


def _sample_row() -> dict[str, Any]:
    """One sample as the results store reads it, every field filled."""
    row: dict[str, Any] = {
        "id": int(SENTINELS["row_id"]),
        "created_at": datetime.now(UTC),
        "experiment_version": 1,
        "variant_kind": "engine",
        "shadow_request_id": SENTINELS["shadow_request"],
        "primary_request_id": SENTINELS["primary_request"],
        "source_model": MODEL,
        "surface": "chat",
        "stream": True,
        "request_source": "interactive",
        "user_id": SENTINELS["user"],
        "credential_owner_id": SENTINELS["owner"],
        "role": SENTINELS["role"],
        "prompt_chars": 42,
        "decline_reason": None,
        "target_mode": "route",
        "target_model": LAB,
        "target_route_id": "lab",
        "primary_response_hash": "h1",
        "shadow_response_hash": "h1",
        "has_text": True,
        "prompt": SENTINELS["prompt"],
        "primary_response": SENTINELS["answer"],
        "shadow_response": SENTINELS["shadow_answer"],
        "metadata": {"note": SENTINELS["metadata"]},
    }
    for arm in ("primary", "shadow"):
        row.update(
            {
                f"{arm}_status_code": 200,
                f"{arm}_endpoint_id": SENTINELS["endpoint"],
                f"{arm}_served_model_id": SENTINELS["served"],
                f"{arm}_latency_ms": 100,
                f"{arm}_ttft_ms": 10,
                f"{arm}_prompt_tokens": 5,
                f"{arm}_completion_tokens": 7,
                f"{arm}_reasoning_tokens": 0,
                f"{arm}_cache_read_tokens": 0,
                f"{arm}_cost_usd": 0.001,
                f"{arm}_finish_reason": "stop",
                f"{arm}_error": SENTINELS["error"],
                f"{arm}_response_chars": 30,
            }
        )
    row.update({"shadow_status": "ok", "shadow_error_class": None, "shadow_started_after_ms": 4})
    return row


def _results_store() -> MagicMock:
    store = MagicMock()
    store.persist_text = True
    store.spend_today = AsyncMock(return_value={})
    store.delete_experiment_results = AsyncMock(return_value=True)
    store.summary = AsyncMock(side_effect=lambda *a, **k: _summary())
    store.list_samples = AsyncMock(return_value=([_sample_row()], None))
    store.list_samples_by_minute = AsyncMock(return_value=([_sample_row()], None))
    store.get_sample = AsyncMock(return_value=_sample_row())
    return store


@dataclass
class _Api:
    client: AsyncClient
    app: FastAPI
    rows: dict[str, dict[str, Any]]
    op_store: MagicMock
    resolver: ExperimentResolver
    store: MagicMock
    audit: AsyncMock
    consent: dict[str, bool]

    def seed(self, experiment: Experiment) -> None:
        key = setting_key(experiment.experiment_id)
        self.rows[key] = {
            "key": key,
            "value": encode_experiment(experiment),
            "value_type": "json",
            "updated_at": experiment.updated_at,
            "updated_by": experiment.updated_by,
        }

    def stored(self, experiment_id: str = "oe-study") -> Experiment:
        return decode_experiment(self.rows[setting_key(experiment_id)]["value"])


@pytest.fixture
async def api(monkeypatch) -> AsyncIterator[_Api]:
    monkeypatch.setenv(
        research_auth.SETTING,
        json.dumps(
            [
                {
                    "id": "openeval-1",
                    "sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            ]
        ),
    )
    monkeypatch.setenv("GATEWAY_GRANT_DISPATCH_TOKEN", "dispatch-token-" + "d" * 32)
    monkeypatch.setenv("ADMIN_TOKEN", "admin-token-" + "a" * 32)
    # The key the samples' cursors are sealed under is derived from it.
    monkeypatch.setenv("JWT_SECRET_KEY", JWT_SECRET)
    get_settings.cache_clear()
    research_auth._CACHE.clear()
    rows: dict[str, dict[str, Any]] = {}
    op_store = _operational_store(rows)
    resolver = ExperimentResolver(op_store)
    await resolver.load_all()
    store = _results_store()
    app = FastAPI()
    install_error_handlers(app)
    app.state.services = AppServices(
        router=_router(),
        operational_store=op_store,
        experiment_resolver=resolver,
        experiment_store=store,
    )
    app.include_router(research.router)
    audit = AsyncMock()
    monkeypatch.setattr(research, "log_admin_action", audit)
    consent = {"collected": True}
    monkeypatch.setattr(research, "research_consent_required", lambda: consent["collected"])
    control.SUMMARY_CACHE.clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield _Api(
            client=client,
            app=app,
            rows=rows,
            op_store=op_store,
            resolver=resolver,
            store=store,
            audit=audit,
            consent=consent,
        )
    control.SUMMARY_CACHE.clear()
    research_auth._CACHE.clear()
    app_config.reset_state()
    get_settings.cache_clear()


def _proposal(**changes: Any) -> dict[str, Any]:
    """A proposal: a hundredth of ``chat-a``'s consenting requests to the lab's route."""
    body: dict[str, Any] = {
        "name": "Latency study",
        "notes": "Approved study 12",
        "source_model": MODEL,
        "target": {"model": LAB, "route_id": "lab"},
        "rate": 0.01,
        "caps": {"daily_requests": 500},
    }
    body.update(changes)
    return body


def _experiment(experiment_id: str = "oe-study", **changes: Any) -> Experiment:
    """A research experiment as a proposal stores it, an hour ago."""
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "experiment_id": experiment_id,
        "name": "Latency study",
        "source_model": MODEL,
        "variant": EngineVariant(EngineTarget(mode="route", model=LAB, route_id="lab")),
        "rate": 0.01,
        "salt": SENTINELS["salt"],
        "expires_at": now + timedelta(days=3),
        "filters": ExperimentFilters(research_consent_only=True),
        "caps": ExperimentCaps(max_in_flight=2, daily_requests=500),
        "created_at": now - timedelta(hours=1),
        "created_by": "research:openeval-1",
        "updated_at": now - timedelta(hours=1),
        "updated_by": "research:openeval-1",
    }
    fields.update(changes)
    return Experiment(**fields)


def _audited(api: _Api) -> dict[str, Any]:
    return api.audit.await_args.kwargs


# -- the credential -----------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token-" + "x" * 40},
        # Neither the cloud agent's token nor the admin token is the research credential.
        {"Authorization": "Bearer dispatch-token-" + "d" * 32},
        {"Authorization": "Bearer admin-token-" + "a" * 32},
    ],
)
async def test_only_the_research_credential_is_accepted(api, headers):
    for method, path in (
        ("GET", f"{BASE}/status"),
        ("GET", f"{BASE}/experiments"),
        ("PUT", f"{BASE}/experiments/oe-study"),
        ("POST", f"{BASE}/experiments/oe-study/stop"),
        ("DELETE", f"{BASE}/experiments/oe-study"),
    ):
        response = await api.client.request(method, path, headers=headers, json=_proposal())

        assert response.status_code == 401, (method, path, response.text)
        assert response.json()["error"]["type"] == "unauthorized"
    assert api.rows == {}


async def test_without_a_credential_the_research_api_is_not_offered(api, monkeypatch):
    monkeypatch.setenv(research_auth.SETTING, "")

    response = await api.client.get(f"{BASE}/status", headers=AUTH)

    assert response.status_code == 404
    assert response.json()["error"]["type"] == "research_api_not_configured"


# -- what the gateway is ------------------------------------------------------


async def test_status_says_whether_proposals_are_taken(api):
    api.seed(_experiment())
    api.seed(_experiment("oe-running", state="running"))
    api.seed(_experiment("admin-own", state="running"))

    body = (await api.client.get(f"{BASE}/status", headers=AUTH)).json()

    assert body["research_consent_collected"] is True
    assert body["experiments_enabled"] is False
    assert (body["research_experiments"], body["running_research_experiments"]) == (2, 1)
    assert body["limits"]["max_research_experiments"] == MAX_RESEARCH_EXPERIMENTS
    assert body["limits"]["max_expiry_days"] == 30
    assert body["limits"]["summary_hours"] == [1, 6, 24, 168, 720]

    api.consent["collected"] = False
    body = (await api.client.get(f"{BASE}/status", headers=AUTH)).json()
    assert body["research_consent_collected"] is False


async def test_a_user_lookup_says_whether_an_account_signs_in_and_reviews_and_nothing_else(api):
    users = {
        "u-admin": {
            "id": "u-admin",
            "status": "active",
            "role": "admin",
            "email": "admin@example.org",
            "email_verified": True,
        },
        # Any account the credential names, one that never used the platform included.
        "u-anyone": {
            "id": "u-anyone",
            "status": "active",
            "role": "pro",
            "email": "anyone@example.org",
            "email_verified": True,
        },
        "u-suspended": {
            "id": "u-suspended",
            "status": "suspended",
            "role": "admin",
            "email": "gone@example.org",
            "email_verified": True,
        },
    }
    api.op_store.get_user_by_id = AsyncMock(side_effect=lambda user_id: users.get(user_id))

    answers = {
        user_id: (await api.client.get(f"{BASE}/users/{user_id}", headers=AUTH)).json()
        for user_id in ("u-admin", "u-anyone", "u-suspended", "u-nobody")
    }

    assert answers == {
        "u-admin": {"user_id": "u-admin", "exists": True, "active": True, "administrator": True},
        "u-anyone": {"user_id": "u-anyone", "exists": True, "active": True, "administrator": False},
        "u-suspended": {
            "user_id": "u-suspended",
            "exists": True,
            "active": False,
            "administrator": False,
        },
        "u-nobody": {
            "user_id": "u-nobody",
            "exists": False,
            "active": False,
            "administrator": False,
        },
    }
    assert set(ResearchUser.model_fields) == {"user_id", "exists", "active", "administrator"}


async def test_models_are_the_chat_models_users_reach(api):
    body = (await api.client.get(f"{BASE}/models", headers=AUTH)).json()

    assert body == {"models": [{"id": MODEL}]}


async def test_targets_are_admin_only_routes_and_users_routes_that_compete_with_nothing(api):
    body = (await api.client.get(f"{BASE}/targets", headers=AUTH)).json()

    targets = {(t["model"], t["route_id"]): t for t in body["targets"]}
    assert set(targets) == {(MODEL, "candidate"), (LAB, "lab")}
    assert targets[(LAB, "lab")] == {
        "model": LAB,
        "route_id": "lab",
        "weight": 1.0,
        "admin_only": True,
        "problem": None,
    }
    assert targets[(MODEL, "candidate")]["admin_only"] is False
    assert "SENTINEL" not in json.dumps(body)
    assert "endpoint" not in json.dumps(body)
    # Where a route goes is not the platform's to know.
    assert "example" not in json.dumps(body)
    assert set(ResearchTargetCandidate.model_fields) == {
        "model",
        "route_id",
        "weight",
        "admin_only",
        "problem",
    }


# -- proposals ----------------------------------------------------------------


async def test_a_proposal_is_stored_stopped_with_the_research_policy(api):
    response = await api.client.put(f"{BASE}/experiments/oe-study", headers=AUTH, json=_proposal())

    assert response.status_code == 200, response.text
    stored = api.stored()
    assert stored.state == "stopped"
    assert stored.filters.research_consent_only is True
    assert (stored.store_text, stored.allow_shared_capacity, stored.priority) == (
        False,
        False,
        "lowest",
    )
    assert stored.variant == EngineVariant(EngineTarget(mode="route", model=LAB, route_id="lab"))
    assert stored.caps.daily_requests == 500
    assert (stored.created_by, stored.updated_by) == ("research:openeval-1", "research:openeval-1")
    body = response.json()
    assert body["state"] == "stopped" and body["active"] is False
    assert body["updated_by"] == "research_platform"
    assert "salt" not in body and "shadow_endpoints" not in body
    audited = _audited(api)
    assert audited["action"] == "experiments.create"
    assert audited["actor"].type == "service" and audited["actor"].id is None
    assert audited["details"]["credential_id"] == "openeval-1"
    assert audited["target"].id == "oe-study"


async def test_a_proposal_may_change_the_shadows_prompt(api):
    prompt = {
        "system": {"at": "start", "text": "Answer formally."},
        "user": {"at": "end", "text": "Be concise."},
    }

    response = await api.client.put(
        f"{BASE}/experiments/oe-study", headers=AUTH, json=_proposal(prompt=prompt)
    )

    assert response.status_code == 200, response.text
    stored = api.stored()
    assert stored.variant == PromptVariant(
        EngineTarget(mode="route", model=LAB, route_id="lab"),
        system=PromptEdit(at="start", text="Answer formally."),
        user=PromptEdit(at="end", text="Be concise."),
    )
    # The research policy holds for a prompt experiment as for any.
    assert (stored.state, stored.store_text, stored.allow_shared_capacity, stored.priority) == (
        "stopped",
        False,
        False,
        "lowest",
    )
    assert stored.filters.research_consent_only is True
    body = response.json()
    assert (body["variant_kind"], body["prompt"]) == ("prompt", prompt)
    assert _audited(api)["action"] == "experiments.create"

    # A replacement without one sends the shadows the user's own prompt again.
    again = await api.client.put(
        f"{BASE}/experiments/oe-study", headers=AUTH, json=_proposal(expected_version=1)
    )

    assert again.status_code == 200, again.text
    assert api.stored().variant == EngineVariant(
        EngineTarget(mode="route", model=LAB, route_id="lab")
    )
    assert (again.json()["variant_kind"], again.json()["prompt"]) == ("engine", None)


@pytest.mark.parametrize(
    ("prompt", "status", "says"),
    [
        ({}, 400, "adds text to the system prompt"),
        ({"user": {"at": "end", "text": " \n "}}, 400, "only whitespace"),
        ({"user": {"at": "end", "text": "x" * 2001}}, 400, "at most 2000 characters"),
        ({"user": {"at": "middle", "text": "x"}}, 422, None),
        ({"user": {"text": "Be concise."}}, 422, None),
        ({"user": {"at": "end", "text": "x", "replace": True}}, 422, None),
        ({"user": {"at": "end", "text": "x"}, "temperature": 0}, 422, None),
    ],
)
async def test_a_prompt_change_must_add_text_somewhere_known(api, prompt, status, says):
    response = await api.client.put(
        f"{BASE}/experiments/oe-study", headers=AUTH, json=_proposal(prompt=prompt)
    )

    assert response.status_code == status, response.text
    if says is not None:
        assert says in response.text
    assert api.rows == {}


@pytest.mark.parametrize(
    "fields",
    [
        {"state": "running"},
        {"password": "anything"},
        {"store_text": True},
        {"allow_shared_capacity": True},
        {"priority": "faithful"},
        {"variant": {"kind": "engine", "target": {"mode": "router", "model": LAB}}},
        {"filters": {"research_consent_only": False}},
        {"filters": {"exclude_users": ["u-1"]}},
    ],
)
async def test_a_proposal_cannot_set_what_the_policy_or_an_administrator_decides(api, fields):
    response = await api.client.put(
        f"{BASE}/experiments/oe-study", headers=AUTH, json=_proposal(**fields)
    )

    assert response.status_code == 422, response.text
    assert api.rows == {}


async def test_a_proposal_needs_a_daily_cap_and_one_route(api):
    for body in (
        _proposal(caps={"max_in_flight": 2}),
        _proposal(target={"model": LAB}),
    ):
        response = await api.client.put(f"{BASE}/experiments/oe-study", headers=AUTH, json=body)
        assert response.status_code == 422, response.text
    assert api.rows == {}


@pytest.mark.parametrize(
    "experiment_id", ["study", "settings", "OE-study", "oe-", "oe-" + "x" * 60]
)
async def test_only_research_ids_are_acted_on(api, experiment_id):
    api.seed(_experiment("study"))

    for method, path in (
        ("GET", f"{BASE}/experiments/{experiment_id}"),
        ("PUT", f"{BASE}/experiments/{experiment_id}"),
        ("POST", f"{BASE}/experiments/{experiment_id}/stop"),
        ("DELETE", f"{BASE}/experiments/{experiment_id}"),
        ("GET", f"{BASE}/experiments/{experiment_id}/summary"),
        ("GET", f"{BASE}/experiments/{experiment_id}/pairs"),
    ):
        response = await api.client.request(method, path, headers=AUTH, json=_proposal())
        assert response.status_code == 404, (method, path, response.text)
        assert response.json()["error"]["type"] == "not_found"
    assert set(api.rows) == {setting_key("study")}


async def test_the_list_holds_research_experiments_only(api):
    api.seed(_experiment())
    api.seed(_experiment("study"))

    body = (await api.client.get(f"{BASE}/experiments", headers=AUTH)).json()

    assert [item["experiment_id"] for item in body["experiments"]] == ["oe-study"]


async def test_no_proposal_is_taken_without_research_consent(api):
    api.consent["collected"] = False

    response = await api.client.put(f"{BASE}/experiments/oe-study", headers=AUTH, json=_proposal())

    assert response.status_code == 409
    assert response.json()["error"]["type"] == "research_consent_not_collected"
    assert api.rows == {}


async def test_a_running_experiment_is_not_replaced(api):
    api.seed(_experiment(state="running"))

    response = await api.client.put(
        f"{BASE}/experiments/oe-study",
        headers=AUTH,
        json=_proposal(expected_version=1, rate=0.5),
    )

    assert response.status_code == 409
    assert response.json()["error"]["type"] == "experiment_running"
    assert api.stored().rate == 0.01


async def test_a_replacement_keeps_an_administrators_filters(api):
    api.seed(
        _experiment(
            filters=ExperimentFilters(
                research_consent_only=True,
                include_roles=("pro",),
                exclude_roles=("internal",),
                exclude_users=(SENTINELS["exclude_user"],),
                exclude_projects=(SENTINELS["exclude_project"],),
                exclude_organizations=(SENTINELS["exclude_organization"],),
            ),
            updated_by=SENTINELS["admin"],
        )
    )

    response = await api.client.put(
        f"{BASE}/experiments/oe-study",
        headers=AUTH,
        json=_proposal(expected_version=1, rate=0.02, filters={"stream": "stream"}),
    )

    assert response.status_code == 200, response.text
    stored = api.stored()
    assert stored.rate == 0.02 and stored.filters.stream == "stream"
    assert stored.filters.exclude_users == (SENTINELS["exclude_user"],)
    assert stored.filters.exclude_organizations == (SENTINELS["exclude_organization"],)
    assert (stored.filters.include_roles, stored.filters.exclude_roles) == (("pro",), ("internal",))
    assert stored.salt == SENTINELS["salt"]
    assert stored.version == 2
    assert _leaks(response.json()) == []
    assert set(response.json()["filters"]) == {
        "research_consent_only",
        "stream",
        "source",
        "max_prompt_chars",
        "surfaces",
    }
    assert _audited(api)["action"] == "experiments.update"


async def test_a_stale_proposal_is_refused(api):
    api.seed(_experiment(version=3))

    for expected in (None, 2):
        response = await api.client.put(
            f"{BASE}/experiments/oe-study", headers=AUTH, json=_proposal(expected_version=expected)
        )
        assert response.status_code == 409, response.text
    assert api.stored().version == 3


async def test_the_research_platform_has_a_share_of_experiments(api):
    for n in range(MAX_RESEARCH_EXPERIMENTS):
        api.seed(_experiment(f"oe-study-{n}"))

    response = await api.client.put(f"{BASE}/experiments/oe-extra", headers=AUTH, json=_proposal())

    assert response.status_code == 422
    assert response.json()["error"]["type"] == "research_experiment_limit"
    replaced = await api.client.put(
        f"{BASE}/experiments/oe-study-0", headers=AUTH, json=_proposal(expected_version=1)
    )
    assert replaced.status_code == 200, replaced.text


@pytest.mark.parametrize(
    ("seeded", "error_type"),
    [
        (
            [f"oe-study-{n}" for n in range(MAX_RESEARCH_EXPERIMENTS - 1)],
            "research_experiment_limit",
        ),
        ([f"admin-{n}" for n in range(MAX_EXPERIMENTS - 1)], "unprocessable_experiment"),
    ],
    ids=["research", "gateway"],
)
async def test_creates_that_race_cannot_pass_a_limit_together(api, seeded, error_type):
    for experiment_id in seeded:
        api.seed(_experiment(experiment_id))
    read = api.op_store.list_settings.side_effect
    both_read = asyncio.Barrier(2)
    reads = 0

    async def read_alongside_the_other():
        # Each create reads the rows, and sees one place left, before either writes.
        nonlocal reads
        reads += 1
        rows = await read()
        if reads <= 2:
            await asyncio.wait_for(both_read.wait(), timeout=5)
        return rows

    api.op_store.list_settings.side_effect = read_alongside_the_other

    first, second = await asyncio.gather(
        api.client.put(f"{BASE}/experiments/oe-first", headers=AUTH, json=_proposal()),
        api.client.put(f"{BASE}/experiments/oe-second", headers=AUTH, json=_proposal()),
    )

    assert sorted([first.status_code, second.status_code]) == [200, 422]
    refused = first if first.status_code == 422 else second
    assert refused.json()["error"]["type"] == error_type
    assert len(api.rows) == len(seeded) + 1
    api.audit.assert_awaited_once()


async def test_an_expiry_past_the_limit_is_refused(api):
    later = (datetime.now(UTC) + timedelta(days=31)).isoformat()
    earlier = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()

    for expires_at in (later, earlier):
        response = await api.client.put(
            f"{BASE}/experiments/oe-study", headers=AUTH, json=_proposal(expires_at=expires_at)
        )
        assert response.status_code == 400, response.text
    assert api.rows == {}


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"rate": 2}, "rate"),
        ({"rate": 0}, "rate"),
        ({"caps": {"daily_requests": 0}}, "daily_requests"),
        ({"caps": {"daily_requests": 500, "max_in_flight": 1000}}, "max_in_flight"),
        ({"caps": {"daily_requests": 500, "timeout_s": 10_000}}, "timeout_s"),
        ({"name": ""}, "name"),
        ({"filters": {"surfaces": []}}, "surfaces"),
    ],
)
async def test_a_field_out_of_range_is_refused_naming_it(api, changes, field):
    """The field check's own message reaches the platform; nothing is stored."""
    response = await api.client.put(
        f"{BASE}/experiments/oe-study", headers=AUTH, json=_proposal(**changes)
    )

    assert response.status_code in (400, 422), response.text
    assert field in response.text
    assert api.rows == {}


async def test_a_refusal_carries_no_other_exceptions_text(api, monkeypatch):
    """An error that is not a field check's is answered with the generic message."""

    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError(SENTINELS["error"])

    monkeypatch.setattr(control, "build_experiment", broken)

    response = await api.client.put(f"{BASE}/experiments/oe-study", headers=AUTH, json=_proposal())

    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "invalid_request"
    assert SENTINELS["error"] not in response.text


async def test_the_platform_never_confirms_a_widening():
    with pytest.raises(Exception) as refused:
        await research._refuse_widening(("start",), "Starting experiment oe-study")

    assert refused.value.status_code == 403
    assert refused.value.detail["error"]["type"] == "research_cannot_start"


# -- stopping and deleting ----------------------------------------------------


async def test_the_platform_stops_a_running_experiment(api):
    api.seed(_experiment(state="running", updated_by=SENTINELS["admin"]))

    response = await api.client.post(f"{BASE}/experiments/oe-study/stop", headers=AUTH)

    assert response.status_code == 200, response.text
    assert api.stored().state == "stopped"
    assert api.stored().updated_by == "research:openeval-1"
    assert _audited(api)["action"] == "experiments.stop"
    assert _audited(api)["actor"].type == "service"


async def test_the_platform_deletes_a_research_experiment_and_its_results(api):
    api.seed(_experiment())

    response = await api.client.delete(f"{BASE}/experiments/oe-study", headers=AUTH)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "experiment_id": "oe-study",
        "deleted": True,
        "results_deleted": True,
    }
    assert api.rows == {}
    api.store.delete_experiment_results.assert_awaited_once_with("oe-study")
    assert _audited(api)["details"]["credential_id"] == "openeval-1"


# -- what the platform reads --------------------------------------------------


async def test_an_experiment_shows_no_administrator_and_no_endpoint(api):
    api.seed(
        _experiment(
            state="running",
            created_by=SENTINELS["admin"],
            updated_by=SENTINELS["admin"],
            filters=ExperimentFilters(
                research_consent_only=True, exclude_users=(SENTINELS["exclude_user"],)
            ),
        )
    )

    single = await api.client.get(f"{BASE}/experiments/oe-study", headers=AUTH)
    listing = await api.client.get(f"{BASE}/experiments", headers=AUTH)

    assert single.status_code == 200, single.text
    assert single.json()["updated_by"] == "administrator"
    assert _leaks(single.json()) == [] and _leaks(listing.json()) == []
    # Admin's own item for it does list the endpoints shadows reach.
    item = await control.describe(api.app.state.services, api.op_store, api.stored())
    assert item.shadow_endpoints == [f"{LAB}:lab"]
    assert f"{LAB}:lab" not in single.text


async def test_the_summary_is_measurements_without_endpoints(api):
    api.seed(_experiment())

    response = await api.client.get(f"{BASE}/experiments/oe-study/summary", headers=AUTH)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body["breakdowns"]) == {"surface", "stream"}
    assert body["metrics"]["latency_ms"]["delta"]["ci95_high"] == 0.9
    assert body["answers"] == {"compared": 2, "identical": 1, "finish_reasons_differ": 0}
    assert _leaks(body) == []


async def test_the_summary_cannot_be_refreshed_past_its_cache(api):
    api.seed(_experiment())

    for _ in range(2):
        response = await api.client.get(
            f"{BASE}/experiments/oe-study/summary?refresh=true", headers=AUTH
        )
        assert response.status_code == 200, response.text

    assert api.store.summary.await_count == 1


async def test_pairs_are_measurements_of_no_one(api):
    api.seed(_experiment())

    response = await api.client.get(f"{BASE}/experiments/oe-study/pairs", headers=AUTH)

    assert response.status_code == 200, response.text
    (sample,) = response.json()["samples"]
    assert sample["primary"]["errored"] is True and sample["shadow"]["errored"] is True
    assert sample["answers_identical"] is True
    assert sample["prompt_chars"] == 42
    assert _leaks(response.json()) == []


async def test_there_is_no_single_sample_endpoint(api):
    api.seed(_experiment())

    response = await api.client.get(
        f"{BASE}/experiments/oe-study/pair?shadow_request_id=x", headers=AUTH
    )

    assert response.status_code in (404, 405)
    api.store.get_sample.assert_not_awaited()


# -- when a sample was taken --------------------------------------------------

#: Samples whose times differ by seconds and microseconds, two of them taken in
#: the same microsecond: newest first, as Admin's pages run.
PAGED = [
    (datetime(2026, 12, 7, 12, 34, 56, 789012, tzinfo=UTC), 50),
    (datetime(2026, 12, 7, 12, 34, 56, 789012, tzinfo=UTC), 49),
    (datetime(2026, 12, 7, 12, 34, 56, tzinfo=UTC), 52),
    (datetime(2026, 12, 7, 12, 33, 7, 250000, tzinfo=UTC), 48),
    (datetime(2026, 12, 7, 11, 59, 59, 999999, tzinfo=UTC), 47),
]
#: Ten samples of one minute, each row id drawn after the one before, as the
#: results table draws them: time order and row id order agree.
ONE_MINUTE = [
    (datetime(2026, 12, 7, 12, 34, second, 1000 * second, tzinfo=UTC), 7000 + second)
    for second in range(0, 60, 6)
]
#: Samples over three minutes: two in one microsecond, row ids out of time
#: order, and a gap in the row ids where other experiments wrote results.
SPREAD = [
    *PAGED,
    *ONE_MINUTE,
    (datetime(2026, 12, 7, 12, 33, 59, 999999, tzinfo=UTC), 7100),
    (datetime(2026, 12, 7, 12, 33, 0, tzinfo=UTC), 46),
    (datetime(2026, 12, 7, 12, 33, 30, tzinfo=UTC), 900_000),
]
PAIRS = f"{BASE}/experiments/oe-study/pairs"


def _to_the_minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _store_holds(api: _Api, held: list[tuple[datetime, int]]) -> None:
    """Have the results store hold samples taken at these times with these row ids.

    It pages through them as the store does: by exact time for Admin, by
    minute and the given rank for the research API. Each sample's
    ``prompt_chars`` is its index in *held*, so a test can tell which it is.
    """
    rows = [
        {**_sample_row(), "id": row_id, "created_at": taken, "prompt_chars": index}
        for index, (taken, row_id) in enumerate(held)
    ]

    def exact(row: dict[str, Any]) -> tuple[datetime, int]:
        return row["created_at"], row["id"]

    async def list_samples(experiment_id, *, since, outcome, limit, before, version):
        after = sorted(
            (row for row in rows if before is None or exact(row) < before), key=exact, reverse=True
        )
        page = after[:limit]
        return page, exact(page[-1]) if len(after) > limit else None

    async def list_samples_by_minute(
        experiment_id, *, rank, since, outcome, limit, before, version
    ):
        def order(row: dict[str, Any]) -> tuple[datetime, bytes, int]:
            return _to_the_minute(row["created_at"]), rank(row["id"]), row["id"]

        after = sorted(rows, key=order, reverse=True)
        if before is not None:
            position = (before[0], rank(before[1]), before[1])
            after = [row for row in after if order(row) < position]
        page = after[:limit]
        return page, (order(page[-1])[0], page[-1]["id"]) if len(after) > limit else None

    api.store.list_samples = AsyncMock(side_effect=list_samples)
    api.store.list_samples_by_minute = AsyncMock(side_effect=list_samples_by_minute)


def _page_through(api: _Api) -> None:
    """Have the results store hold :data:`PAGED`."""
    _store_holds(api, PAGED)


async def _read_pages(
    api: _Api, *, limit: int, path: str = PAIRS, **params: Any
) -> list[dict[str, Any]]:
    """Every page of samples, from the first, each read with the cursor the one before gave."""
    pages: list[dict[str, Any]] = []
    cursor = None
    for _ in range(256):
        query = {"limit": limit, **params, **({"cursor": cursor} if cursor else {})}
        response = await api.client.get(path, headers=AUTH, params=query)
        assert response.status_code == 200, response.text
        pages.append(response.json())
        cursor = pages[-1]["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("the pages never ended")


def _samples(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [sample for page in pages for sample in page["samples"]]


async def _next_cursor(api: _Api, **params: Any) -> str:
    response = await api.client.get(PAIRS, headers=AUTH, params={"limit": 1, **params})
    assert response.status_code == 200, response.text
    return response.json()["next_cursor"]


def _format_1_cursor(experiment_id: str, position: tuple[datetime, int]) -> str:
    """A cursor as the research API sealed them while its pages ran by exact time."""
    micros = (position[0] - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)
    nonce = bytes(12)
    sealed = research._keys().cursors.encrypt(
        nonce, struct.pack(">qq", micros, position[1]), b"\x01" + experiment_id.encode()
    )
    return base64.urlsafe_b64encode(b"\x01" + nonce + sealed).decode().rstrip("=")


def _time_forms(moment: datetime) -> set[bytes]:
    """Every way a cursor could hold *moment*: as text, or as a count of seconds or finer."""
    micros = (moment - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)
    counts = [micros // unit for unit in (1_000_000, 1_000, 1)]
    texts = {
        moment.isoformat(),
        moment.isoformat().replace("+00:00", "Z"),
        moment.isoformat(sep=" "),
        moment.isoformat(timespec="seconds"),
        moment.strftime("%Y%m%d%H%M%S"),
        moment.strftime("%H:%M:%S"),
        repr(moment.timestamp()),
        *(str(count) for count in counts),
    }
    forms = {text.encode() for text in texts}
    for order in "<>":
        forms |= {struct.pack(f"{order}q", count) for count in counts}
        forms.add(struct.pack(f"{order}I", counts[0]))
        forms.add(struct.pack(f"{order}d", moment.timestamp()))
    return forms


def _held(cursor: str) -> bytes:
    """What a cursor holds: its text, and the bytes it decodes to."""
    padded = cursor + "=" * (-len(cursor) % 4)
    return cursor.encode() + b"\n" + base64.urlsafe_b64decode(padded)


def _changed(cursor: str, index: int) -> str:
    """*cursor* with one character replaced by another of the base64url alphabet."""
    index %= len(cursor)
    other = "B" if cursor[index] == "A" else "A"
    return cursor[:index] + other + cursor[index + 1 :]


async def test_pairs_date_each_sample_to_the_minute_and_admin_keeps_the_time(api):
    api.seed(_experiment())
    _page_through(api)

    response = await api.client.get(PAIRS, headers=AUTH)
    admin = await control.list_pairs(
        api.app.state.services,
        api.op_store,
        "oe-study",
        outcome="all",
        limit=1,
        cursor=None,
        hours=None,
        version=None,
    )

    assert response.status_code == 200, response.text
    dated = [datetime.fromisoformat(sample["created_at"]) for sample in response.json()["samples"]]
    assert dated == [_to_the_minute(taken) for taken, _ in PAGED]
    # Admin's own samples keep their exact time and row id, in the order they
    # were taken, and Admin's cursor writes the exact position.
    (sample,) = admin.samples
    assert (sample.created_at, sample.id) == PAGED[0]
    assert admin.next_cursor is not None
    assert _held(admin.next_cursor).endswith(f"\n{PAGED[0][0].isoformat()}|{PAGED[0][1]}".encode())
    assert api.store.list_samples.await_count == 1
    assert api.store.list_samples_by_minute.await_count == 1


async def test_the_summary_dates_a_versions_first_and_newest_sample_to_the_minute(api):
    api.seed(_experiment())
    newest, first = PAGED[0][0], PAGED[-1][0]
    api.store.summary.side_effect = lambda *a, **k: {
        **_summary(),
        "versions": [{"version": 1, "samples": 5, "first_at": first, "last_at": newest}],
    }

    response = await api.client.get(f"{BASE}/experiments/oe-study/summary", headers=AUTH)

    assert response.status_code == 200, response.text
    (row,) = response.json()["versions"]
    assert datetime.fromisoformat(row["first_at"]) == _to_the_minute(first)
    assert datetime.fromisoformat(row["last_at"]) == _to_the_minute(newest)


async def test_a_cursor_pages_through_every_sample_and_holds_no_time(api):
    api.seed(_experiment())
    _page_through(api)

    pages = await _read_pages(api, limit=2)

    held = [PAGED[sample["prompt_chars"]] for sample in _samples(pages)]
    assert sorted(held) == sorted(PAGED)
    # Each page starts where the one before ended: the minute of its last
    # sample, and that sample's row id.
    befores = [call.kwargs["before"] for call in api.store.list_samples_by_minute.await_args_list]
    ends = [PAGED[page["samples"][-1]["prompt_chars"]] for page in pages[:-1]]
    assert befores == [None, *((_to_the_minute(taken), row_id) for taken, row_id in ends)]
    api.store.list_samples.assert_not_awaited()
    # Every cursor is as long as any other, whatever its position.
    cursors = [page["next_cursor"] for page in pages[:-1]]
    assert len(cursors) == 2 and len({len(cursor) for cursor in cursors}) == 1
    assert all(len(cursor) <= 512 for cursor in cursors)
    for cursor in cursors:
        for taken, _ in PAGED:
            assert [form for form in _time_forms(taken) if form in _held(cursor)] == [], cursor
    # Admin's cursor for the same position would have been caught.
    admin = control.ADMIN_PAGING.encode("oe-study", PAGED[1])
    assert any(form in _held(admin) for form in _time_forms(PAGED[1][0]))


async def test_paging_returns_every_sample_exactly_once(api):
    api.seed(_experiment())
    _store_holds(api, SPREAD)

    orders = {}
    for limit in (1, 2, 3, 4, 7, 10, 50):
        samples = _samples(await _read_pages(api, limit=limit))
        orders[limit] = [sample["prompt_chars"] for sample in samples]
        # Every sample once, none twice, newest minute first.
        assert sorted(orders[limit]) == list(range(len(SPREAD))), limit
        minutes = [datetime.fromisoformat(sample["created_at"]) for sample in samples]
        assert minutes == sorted(minutes, reverse=True), limit
    # The pages split one order, whatever their size.
    assert len({tuple(order) for order in orders.values()}) == 1


async def test_the_order_within_a_minute_follows_neither_time_nor_row_id(api, monkeypatch):
    api.seed(_experiment())

    async def row_ids(held: list[tuple[datetime, int]]) -> list[int]:
        """The row ids of one page of *held*, in the order the research API lists them."""
        _store_holds(api, held)
        response = await api.client.get(PAIRS, headers=AUTH, params={"limit": 50})
        assert response.status_code == 200, response.text
        return [held[sample["prompt_chars"]][1] for sample in response.json()["samples"]]

    listed = await row_ids(ONE_MINUTE)
    # Time order and row id order agree in ONE_MINUTE; the page follows neither.
    in_time_order = [row_id for _, row_id in sorted(ONE_MINUTE)]
    assert sorted(listed) == in_time_order
    assert listed not in (in_time_order, in_time_order[::-1])
    # The same samples taken the other way round within the minute keep their order.
    times = [taken for taken, _ in ONE_MINUTE]
    retimed = [(taken, row_id) for taken, (_, row_id) in zip(times[::-1], ONE_MINUTE, strict=True)]
    assert await row_ids(retimed) == listed
    # A gateway with another JWT_SECRET_KEY orders them otherwise: the order is
    # set by a key, which no caller holds.
    monkeypatch.setenv("JWT_SECRET_KEY", "another-" + JWT_SECRET)
    get_settings.cache_clear()
    assert sorted(await row_ids(ONE_MINUTE)) == in_time_order
    assert await row_ids(ONE_MINUTE) != listed


async def test_ids_are_opaque_and_stable_across_pages(api, monkeypatch):
    api.seed(_experiment())
    api.seed(_experiment("oe-other"))
    _store_holds(api, SPREAD)

    def ids_of(pages: list[dict[str, Any]]) -> dict[int, str]:
        return {sample["prompt_chars"]: sample["id"] for sample in _samples(pages)}

    one_page = ids_of(await _read_pages(api, limit=50))
    one_by_one = ids_of(await _read_pages(api, limit=1))
    again = ids_of(await _read_pages(api, limit=3))

    # The same id for a sample on every page, whatever the page size.
    assert one_page == one_by_one == again
    assert len(set(one_page.values())) == len(SPREAD)
    for index, sample_id in one_page.items():
        row_id = SPREAD[index][1]
        assert isinstance(sample_id, str) and len(sample_id) == 22, sample_id
        raw = base64.urlsafe_b64decode(sample_id + "==")
        assert len(raw) == 16
        # No form of the row id.
        held = sample_id.encode() + b"\n" + raw
        forms = {str(row_id).encode()} | {
            struct.pack(f"{order}{size}", row_id) for order in "<>" for size in "qI"
        }
        assert [form for form in forms if form in held] == [], (row_id, sample_id)
    # Within a minute the samples run by id, highest first, so their order
    # tells no more than the ids do.
    minutes: dict[str, list[str]] = {}
    for sample in _samples(await _read_pages(api, limit=50)):
        minutes.setdefault(sample["created_at"], []).append(sample["id"])
    assert max(len(ids) for ids in minutes.values()) >= len(ONE_MINUTE)
    assert all(ids == sorted(ids, reverse=True) for ids in minutes.values())
    # The same rows read as another experiment's have other ids.
    other = ids_of(await _read_pages(api, limit=50, path=f"{BASE}/experiments/oe-other/pairs"))
    assert set(other.values()).isdisjoint(one_page.values())
    # Another JWT_SECRET_KEY gives every sample a new id.
    monkeypatch.setenv("JWT_SECRET_KEY", "another-" + JWT_SECRET)
    get_settings.cache_clear()
    rotated = ids_of(await _read_pages(api, limit=50))
    assert set(rotated.values()).isdisjoint(one_page.values())


async def test_a_cursor_is_new_every_time_and_each_continues_alike(api):
    api.seed(_experiment())
    _page_through(api)

    first, again = await _next_cursor(api), await _next_cursor(api)
    pages = [
        (await api.client.get(PAIRS, headers=AUTH, params={"limit": 1, "cursor": cursor})).json()
        for cursor in (first, again)
    ]
    both = (await api.client.get(PAIRS, headers=AUTH, params={"limit": 2})).json()["samples"]

    assert first != again
    assert [page["samples"][0]["id"] for page in pages] == [both[1]["id"], both[1]["id"]]


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda cursor: _changed(cursor, 0), id="format"),
        pytest.param(lambda cursor: _changed(cursor, 5), id="nonce"),
        pytest.param(lambda cursor: _changed(cursor, 30), id="position"),
        pytest.param(lambda cursor: _changed(cursor, -1), id="tag"),
        pytest.param(lambda cursor: cursor[:-4], id="cut_short"),
        pytest.param(lambda cursor: cursor + "AAAA", id="lengthened"),
        pytest.param(lambda cursor: cursor + "=", id="padded"),
        pytest.param(
            lambda _cursor: research._seal_cursor("oe-other", PAGED[0]), id="another_experiment"
        ),
        pytest.param(
            lambda _cursor: control.ADMIN_PAGING.encode("oe-study", PAGED[0]), id="admins"
        ),
        pytest.param(lambda _cursor: _format_1_cursor("oe-study", PAGED[0]), id="format_1"),
    ],
)
async def test_a_tampered_cursor_answers_400(api, tamper):
    api.seed(_experiment())
    _page_through(api)
    cursor = await _next_cursor(api)
    api.store.list_samples_by_minute.reset_mock()

    response = await api.client.get(
        PAIRS, headers=AUTH, params={"limit": 1, "cursor": tamper(cursor)}
    )

    assert response.status_code == 400, response.text
    assert response.json()["error"] == {"type": "invalid_request", "message": "Invalid cursor"}
    api.store.list_samples_by_minute.assert_not_awaited()
    api.store.list_samples.assert_not_awaited()


async def test_a_cursor_from_before_the_jwt_secret_changed_answers_400(api, monkeypatch):
    api.seed(_experiment())
    _page_through(api)
    cursor = await _next_cursor(api)
    monkeypatch.setenv("JWT_SECRET_KEY", "another-" + JWT_SECRET)
    get_settings.cache_clear()

    response = await api.client.get(PAIRS, headers=AUTH, params={"limit": 1, "cursor": cursor})

    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "invalid_request"


async def test_without_a_jwt_secret_no_sample_is_read(api, monkeypatch):
    api.seed(_experiment())
    _page_through(api)
    monkeypatch.setenv("JWT_SECRET_KEY", "")
    get_settings.cache_clear()

    # Even a first page: the samples' ids and order need the key.
    response = await api.client.get(PAIRS, headers=AUTH)

    assert response.status_code == 503, response.text
    assert response.json()["error"]["type"] == "unavailable"
    api.store.list_samples_by_minute.assert_not_awaited()
    api.store.list_samples.assert_not_awaited()


async def test_a_minute_too_full_to_order_answers_422_and_says_how_to_narrow(api):
    api.seed(_experiment())
    _page_through(api)
    minute = datetime(2026, 12, 7, 12, 34, tzinfo=UTC)
    api.store.list_samples_by_minute.side_effect = MinuteSampleLimitReached(
        minute, MAX_MINUTE_SAMPLES
    )

    response = await api.client.get(PAIRS, headers=AUTH, params={"limit": 5})

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["type"] == "minute_sample_limit"
    assert f"{MAX_MINUTE_SAMPLES:,}" in error["message"]
    assert "2026-12-07 12:34 UTC" in error["message"]
    assert "outcome or version" in error["message"]


async def test_one_function_names_a_pages_samples_and_orders_them(api, monkeypatch):
    api.seed(_experiment())
    _store_holds(api, ONE_MINUTE)
    derived: list[str] = []
    real = research._sample_ids

    def counted(experiment_id: str):
        derived.append(experiment_id)
        return real(experiment_id)

    monkeypatch.setattr(research, "_sample_ids", counted)

    response = await api.client.get(PAIRS, headers=AUTH, params={"limit": 50})

    assert response.status_code == 200, response.text
    assert derived == ["oe-study"]
    ids = [sample["id"] for sample in response.json()["samples"]]
    assert ids == sorted(ids, reverse=True)


# -- the projections ----------------------------------------------------------


def _admin_item() -> ExperimentItem:
    """Admin's item for a research experiment, with a sentinel in every field the platform must not see."""
    now = datetime.now(UTC)
    return ExperimentItem(
        experiment_id="oe-study",
        name="Latency study",
        notes="",
        source_model=MODEL,
        variant=ExperimentVariantSpec(
            kind="engine", target=ExperimentTargetSpec(mode="route", model=LAB, route_id="lab")
        ),
        rate=0.01,
        sample_by="conversation",
        salt=SENTINELS["salt"],
        filters=ExperimentFiltersSpec(
            include_roles=[SENTINELS["include_role"]],
            exclude_roles=[SENTINELS["exclude_role"]],
            exclude_users=[SENTINELS["exclude_user"]],
            exclude_projects=[SENTINELS["exclude_project"]],
            exclude_organizations=[SENTINELS["exclude_organization"]],
            research_consent_only=True,
            surfaces=["chat"],
        ),
        caps=ExperimentCapsSpec(daily_requests=500),
        priority="lowest",
        store_text=False,
        state="running",
        expires_at=now,
        allow_shared_capacity=False,
        version=2,
        created_at=now,
        created_by=SENTINELS["admin"],
        updated_at=now,
        updated_by=SENTINELS["admin"],
        active=True,
        warnings=["new_upstream"],
        shadow_endpoints=[SENTINELS["endpoint"]],
        effective_max_in_flight=2,
        applied_here=True,
        isolation_breaches={SENTINELS["breach"]: 1},
        spend_today=ExperimentSpend(cost_usd=0.5, copied=3),
    )


def test_an_items_projection_carries_nothing_denied():
    projected = project_experiment(_admin_item(), platform_prefix=research.PLATFORM_PREFIX)

    assert _leaks(projected.model_dump(mode="json")) == []
    assert projected.updated_by == "administrator"
    assert projected.filters.surfaces == ["chat"]
    assert projected.spend_today is not None and projected.spend_today.copied == 3
    assert (projected.variant_kind, projected.prompt) == ("engine", None)


def test_a_prompt_experiments_projection_carries_its_change():
    item = _admin_item()
    item.variant = ExperimentVariantSpec(
        kind="prompt",
        target=ExperimentTargetSpec(mode="route", model=LAB, route_id="lab"),
        user=ExperimentPromptEditSpec(at="end", text="Be concise."),
    )

    projected = project_experiment(item, platform_prefix=research.PLATFORM_PREFIX)

    assert projected.variant_kind == "prompt"
    assert projected.prompt == ResearchPromptView(
        user=ResearchPromptEditView(at="end", text="Be concise.")
    )
    assert _leaks(projected.model_dump(mode="json")) == []


def test_a_samples_projection_carries_nothing_denied():
    row = _sample_row()
    sample = ExperimentSample(
        **{
            name: row[name]
            for name in (
                "id",
                "created_at",
                "experiment_version",
                "variant_kind",
                "shadow_request_id",
                "primary_request_id",
                "source_model",
                "surface",
                "stream",
                "request_source",
                "user_id",
                "credential_owner_id",
                "role",
                "prompt_chars",
                "decline_reason",
                "target_mode",
                "target_model",
                "target_route_id",
            )
        },
        primary=ExperimentPrimaryArm(
            endpoint_id=SENTINELS["endpoint"],
            served_model_id=SENTINELS["served"],
            error=SENTINELS["error"],
        ),
        shadow=ExperimentShadowArm(
            endpoint_id=SENTINELS["endpoint"],
            served_model_id=SENTINELS["served"],
            error=SENTINELS["error"],
            status="error",
            error_class="upstream_timeout",
        ),
        answers_identical=False,
        has_text=True,
        text=ExperimentSampleText(
            prompt=SENTINELS["prompt"],
            primary_response=SENTINELS["answer"],
            shadow_response=SENTINELS["shadow_answer"],
        ),
        metadata={"note": SENTINELS["metadata"]},
    )
    given: list[int] = []

    def opaque(row_id: int) -> str:
        given.append(row_id)
        return "OPAQUE-SAMPLE-ID"

    projected = project_sample(sample, sample_id=opaque)

    assert _leaks(projected.model_dump(mode="json")) == []
    assert projected.shadow.error_class == "upstream_timeout"
    # The id is the one the router gives for the row, never the row id itself.
    assert given == [int(SENTINELS["row_id"])]
    assert projected.id == "OPAQUE-SAMPLE-ID"


def test_a_samples_projection_has_no_seconds():
    taken = datetime(2026, 12, 7, 12, 34, 56, 789012, tzinfo=UTC)
    sample = ExperimentSample(
        id=1,
        created_at=taken,
        experiment_version=1,
        variant_kind="engine",
        shadow_request_id="s",
        source_model=MODEL,
        surface="chat",
        stream=False,
        primary=ExperimentPrimaryArm(),
        shadow=ExperimentShadowArm(),
    )

    projected = project_sample(sample, sample_id=lambda _row_id: "opaque")

    assert projected.created_at == datetime(2026, 12, 7, 12, 34, tzinfo=UTC)
    assert (projected.created_at.second, projected.created_at.microsecond) == (0, 0)
    assert projected.model_dump(mode="json")["created_at"] == "2026-12-07T12:34:00Z"
    # The admin model the projection read from keeps the exact time.
    assert sample.created_at == taken


def test_a_field_admin_gains_later_is_not_copied():
    class LaterSample(ExperimentSample):
        caller_ip: str = SENTINELS["user"]

    row = _sample_row()
    sample = LaterSample(
        id=1,
        created_at=row["created_at"],
        experiment_version=1,
        variant_kind="engine",
        shadow_request_id="s",
        source_model=MODEL,
        surface="chat",
        stream=False,
        primary=ExperimentPrimaryArm(),
        shadow=ExperimentShadowArm(),
    )

    projected = project_sample(sample, sample_id=lambda _row_id: "opaque")

    assert _leaks(projected.model_dump(mode="json")) == []


def test_the_allowlists_are_these_fields():
    """Adding a field here is a decision about what the research platform receives."""
    assert set(ResearchSample.model_fields) == {
        "id",
        "created_at",
        "experiment_version",
        "variant_kind",
        "source_model",
        "surface",
        "stream",
        "request_source",
        "prompt_chars",
        "decline_reason",
        "target_mode",
        "target_model",
        "target_route_id",
        "primary",
        "shadow",
        "answers_identical",
    }
    # A sample's id is opaque text, never the results' integer row id.
    assert ResearchSample.model_fields["id"].annotation is str
    assert set(ResearchPrimaryArm.model_fields) == {
        "status_code",
        "latency_ms",
        "ttft_ms",
        "prompt_tokens",
        "completion_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cost_usd",
        "finish_reason",
        "response_chars",
        "errored",
    }
    assert set(ResearchShadowArm.model_fields) - set(ResearchPrimaryArm.model_fields) == {
        "status",
        "error_class",
        "started_after_ms",
    }
    assert {"salt", "created_by", "shadow_endpoints", "isolation_breaches"}.isdisjoint(
        ResearchExperiment.model_fields
    )
    # What a prompt experiment's shadows add to the prompt: the experiment's own text.
    assert {"variant_kind", "prompt"} <= set(ResearchExperiment.model_fields)
    assert set(ResearchPromptView.model_fields) == {"system", "user"}
    assert set(ResearchPromptEditView.model_fields) == {"at", "text"}
    assert "breakdowns" in ResearchSummary.model_fields
