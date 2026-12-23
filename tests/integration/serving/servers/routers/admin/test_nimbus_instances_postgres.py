"""The Nimbus admin API commits each instance with its audit entry and checks route bindings."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from serving.config import app_config, nimbus_catalog, nimbus_routes
from serving.config.app_config_store import AppConfigStore
from serving.config.nimbus_instances import SETTING_KEY, load_document
from serving.config.settings import get_settings
from serving.servers.deps import AppServices
from serving.servers.routers.admin import nimbus, provider_routes
from serving.storage.cache import CachedOperationalStore
from serving.storage.cache_backend import InMemoryCache
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import migrations as mig, postgres
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON
from tests.fixtures.provider_stats import app as admin_app

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]
BASE = "/admin/nimbus/instances"
MODEL_ID = "org/nimbus-admin-test"
MODEL = f"/admin/nimbus/model?model_id={MODEL_ID}"
STRATEGY_KEY = f"model_router_strategy:{MODEL_ID}"
SPEC = {
    "engine_url": "http://127.0.0.1:30000/v1",
    "base_profile_json": NIMBUS_PROFILE_JSON,
}


def version(revision):
    return {"expected_epoch": "0", "expected_revision": revision}


@pytest.fixture
async def database():
    """Include the routing source revision seeded by the migrations."""
    async with mig.scratch_database() as db:
        await mig.upgrade(db)
        yield db


async def test_instance_concurrent_writers_and_rollback(monkeypatch, tmp_path, database):
    monkeypatch.setenv("NIMBUS_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    get_settings.cache_clear()
    pool = await postgres.create_pool(database=database, min_size=1, max_size=4)
    monkeypatch.setattr(app_config, "attached_store", lambda: AppConfigStore(pool))
    store = CachedOperationalStore(PostgresOperationalStore(pool), InMemoryCache())
    app = FastAPI()
    app.include_router(nimbus.router)
    app.state.services = AppServices(router=None, operational_store=store)
    catalog = {
        "models": [
            {
                "id": MODEL_ID,
                "route": [
                    {"base_url": "https://api.example.com/v1", "deployment_type": "provider_api"}
                ],
            }
        ]
    }
    monkeypatch.setattr(nimbus_catalog, "_catalog", AsyncMock(return_value=catalog))
    monkeypatch.setattr(provider_routes, "validate_nimbus_model", AsyncMock())
    refresh = AsyncMock()
    monkeypatch.setattr(provider_routes, "refresh_nimbus_model", refresh)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(BASE)).status_code == 401
            client.headers["Authorization"] = "Bearer test-admin"
            engine = {"base_url": SPEC["engine_url"], "provider_model_id": "served", "spec": SPEC}
            body = version(0) | {
                "expected_strategy": "fixed",
                "strategy": "nimbus",
                "remote_strategy": "fixed",
                "cloud_ttft": {"fixed_ms": 200, "per_input_token_ms": 0.04},
                "engines": [engine],
            }
            assert (await client.post(BASE, json=SPEC | version(0))).status_code == 405
            # A shared admin token by itself cannot retarget prompts and credentials.
            assert (await client.put(MODEL, json=body)).status_code == 403
            confirm = AsyncMock()
            monkeypatch.setattr(nimbus, "ask_then_confirm_administrator", confirm)
            response = await client.put(MODEL, json=body | {"password": "not-persisted"})
            assert response.status_code == 200, response.text
            confirm.assert_awaited_once()
            assert not response.json()["manager_applied"]
            assert "not-persisted" not in (await store.get_setting(SETTING_KEY))["value"]
            assert (
                "not-persisted" not in (await store.get_setting(nimbus_routes.SETTING_KEY))["value"]
            )
            assert (await store.get_setting(STRATEGY_KEY))["value"] == "fixed"
            detail = (await client.get(BASE, params={"model_id": MODEL_ID})).json()
            assert detail["strategy"] == "nimbus"
            key = detail["instances"][0]["instance_id"]
            assert detail["model"]["engines"][0]["instance_id"] == key
            assert detail["instances"][0]["models"] == [MODEL_ID]
            assert not detail["manager_reachable"]
            assert detail["instances"][0]["engine_url"] == "http://127.0.0.1:30000"
            assert detail["instances"][0]["state"] == "unknown"
            assert detail["instances"][0]["pid"] is None
            assert (
                await client.put(
                    MODEL,
                    json=body
                    | version(1)
                    | {
                        "expected_strategy": "nimbus",
                        "engines": [engine | {"instance_id": "other"}],
                    },
                )
            ).status_code == 422

            updates = await asyncio.gather(
                *(
                    client.put(f"{BASE}/{key}", json=SPEC | version(1) | {"label": label})
                    for label in ("writer1", "writer2")
                )
            )
            assert sorted(r.status_code for r in updates) == [200, 409]
            assert (await load_document(store))["revision"] == 2
            confirm.assert_awaited_once()  # label edits need no new proof
            for revision, action in enumerate(("start", "restart", "stop"), 2):
                if action == "stop":
                    assert (
                        await client.delete(f"{BASE}/{key}", params=version(revision))
                    ).status_code == 409
                    forced = await client.post(
                        f"{BASE}/{key}/stop", params=version(revision) | {"force": True}
                    )
                    assert forced.status_code == 422
                response = await client.post(f"{BASE}/{key}/{action}", params=version(revision))
                assert response.status_code == 200, response.text
                saved = (await load_document(store))["instances"][key]
                assert saved["enabled"] is (action != "stop")
            assert saved["restart_generation"] == 1
            remove = version(5) | {
                "expected_strategy": "nimbus",
                "strategy": "routewise",
                "remote_strategy": "fixed",
                "engines": [],
            }
            assert (await client.put(MODEL, json=remove)).status_code == 409
            stale = version(5) | {"expected_epoch": "123"}
            assert (await client.delete(f"{BASE}/{key}", params=stale)).status_code == 409
            # Neither an unreachable manager nor an older stop proves this process is gone.
            assert (await client.delete(f"{BASE}/{key}", params=version(5))).status_code == 409
            state = {"epoch": "0", "revision": 4, "instances": {key: {"state": "stopped"}}}
            monkeypatch.setattr(nimbus, "manager_state", AsyncMock(return_value=state))
            assert (await client.delete(f"{BASE}/{key}", params=version(5))).status_code == 409
            state["revision"] = 5
            # Stopping permits a joint removal only. A standalone delete would orphan its binding.
            assert (await client.delete(f"{BASE}/{key}", params=version(5))).status_code == 409
            # A failed audit insert must roll back both settings, strategy and routing revision.
            revision_sql = "SELECT revision FROM routing_config_revisions WHERE model_id=$1"
            committed = await pool.fetchval(revision_sql, MODEL_ID)
            assert committed is not None
            with monkeypatch.context() as patch:
                patch.setattr(
                    nimbus,
                    "log_admin_action",
                    AsyncMock(side_effect=HTTPException(409)),
                )
                assert (await client.put(MODEL, json=remove)).status_code == 409
                assert (await load_document(store))["revision"] == 5
                assert (await nimbus_routes.load(store))[MODEL_ID] == detail["model"]
                assert (await store.get_setting(STRATEGY_KEY))["value"] == "fixed"
                assert await pool.fetchval(revision_sql, MODEL_ID) == committed
                refresh.assert_awaited_once()
            response = await client.put(MODEL, json=remove)
            assert response.status_code == 200, response.text
            assert refresh.await_count == 2
            assert await pool.fetchval(revision_sql, MODEL_ID) > committed
            assert (await store.get_setting(STRATEGY_KEY))["value"] == "routewise"
            assert await nimbus_routes.load(store) == {}
            assert (await load_document(store))["instances"] == {}
            assert (
                await pool.fetchval(
                    "SELECT count(*) FROM admin_audit_log WHERE target_id IN ($1,$2)",
                    SETTING_KEY,
                    MODEL_ID,
                )
                == 6
            )

            edited = await pool.fetchval(
                "SELECT details FROM admin_audit_log WHERE action = 'nimbus.edit'"
            )
            assert json.loads(edited)["target_changed"] is False

            # Static lease legs also support a model-level opt-in, with no runtime
            # engines. Fixed removes the overlay and leaves the cloud marker intact.
            catalog["models"][0]["route"].append(
                {
                    "base_url": "http://127.0.0.1:32000/v1",
                    "admission": "nimbus",
                    "admission_lease_socket": "/tmp/static-nimbus.sock",
                }
            )
            static = (
                body
                | version(6)
                | {
                    "expected_strategy": "routewise",
                    "engines": [],
                    "remote_strategy": "routewise",
                }
            )
            response = await client.put(MODEL, json=static)
            assert response.status_code == 200, response.text
            assert (await nimbus_routes.load(store))[MODEL_ID]["active"]
            assert (await store.get_setting(STRATEGY_KEY))["value"] == "routewise"
            fixed = static | version(7) | {"expected_strategy": "nimbus", "strategy": "fixed"}
            assert (await client.put(MODEL, json=static)).status_code == 409
            response = await client.put(MODEL, json=fixed)
            assert response.status_code == 200, response.text
            assert await nimbus_routes.load(store) == {}
            assert (await store.get_setting(STRATEGY_KEY))["value"] == "fixed"
    finally:
        await pool.close()
        get_settings.cache_clear()


async def test_nimbus_decisions_count_only_successful_final_destinations(database):
    """One answer per request, independent of route edits, retries, and pool policy."""
    pool = await postgres.create_pool(database=database, min_size=1, max_size=2)
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    local = {"nimbus": {"destination": "local"}}
    remote = {"nimbus": {"destination": "remote"}}
    cases = [
        (1, 200, local),
        (1, 200, {**remote, "offload": "declined_at_cutoff", "routewise": {"hedged": True}}),
        (3, 200, {**remote, "failed_attempts": [{"backend": "local"}]}),
        (25, 200, local),
        (8 * 24, 200, remote),
        (31 * 24, 200, local),
        (1, 200, {"backend": "local"}),
        (1, 200, {"offload": "last_resort"}),
        (1, 200, {"nimbus": {"destination": "unknown"}}),
        (1, 200, {**local, "synthetic_probe": True}),
        (1, 200, {**remote, "empty_completion": True}),
        (1, 499, local),
        (1, 503, remote),
    ]
    try:
        await pool.executemany(
            """INSERT INTO api_logs (request_id, model_id, provider, timestamp, status_code, metadata)
               VALUES ($1, $2, 'test', $3, $4, $5::jsonb)""",
            [
                (str(i), MODEL_ID, now - timedelta(hours=hours), status, json.dumps(metadata))
                for i, (hours, status, metadata) in enumerate(cases)
            ]
            + [
                ("other", "another-model", now, 200, json.dumps(local)),
                (
                    "alias",
                    "old-name",
                    now - timedelta(hours=1),
                    200,
                    json.dumps({"nimbus": {"model_id": MODEL_ID, "destination": "local"}}),
                ),
                (
                    "rebound",
                    MODEL_ID,
                    now,
                    200,
                    json.dumps({"nimbus": {"model_id": "another-model", "destination": "remote"}}),
                ),
            ],
        )
        path = "/admin/nimbus/decisions"
        async with AsyncClient(
            transport=ASGITransport(app=admin_app(pool)), base_url="http://test"
        ) as client:
            response = await client.get(path, params={"model_id": MODEL_ID})
            assert response.status_code == 200
            data = response.json()
            assert (data["model_id"], data["range"], data["bucket_seconds"]) == (
                MODEL_ID,
                "24h",
                3600,
            )
            assert (data["local"], data["remote"]) == (2, 2)
            assert [
                (datetime.fromisoformat(b["bucket_start"]), b["local"], b["remote"])
                for b in data["buckets"]
            ] == [(now - timedelta(hours=3), 0, 1), (now - timedelta(hours=1), 2, 1)]
            for window, width, counts in [("7d", 21600, (3, 2)), ("30d", 86400, (3, 3))]:
                response = await client.get(path, params={"model_id": MODEL_ID, "range": window})
                data = response.json()
                assert data["bucket_seconds"] == width
                assert (data["local"], data["remote"]) == counts
    finally:
        await pool.close()
