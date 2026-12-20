"""The Nimbus admin API commits each instance with its audit entry and checks route bindings."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from serving.config import app_config, nimbus_catalog
from serving.config.app_config_store import AppConfigStore
from serving.config.nimbus_instances import SETTING_KEY, load_document
from serving.config.settings import get_settings
from serving.servers.deps import AppServices
from serving.servers.routers.admin import nimbus
from serving.storage.cache import CachedOperationalStore
from serving.storage.cache_backend import InMemoryCache
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]
BASE = "/admin/nimbus/instances"
SPEC = {
    "engine_url": "http://127.0.0.1:30000/v1",
    "base_profile_json": NIMBUS_PROFILE_JSON,
}


def version(revision):
    return {"expected_epoch": "0", "expected_revision": revision}


async def test_instance_concurrent_writers_and_rollback(monkeypatch, tmp_path):
    monkeypatch.setenv("NIMBUS_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    get_settings.cache_clear()
    pool = await postgres.create_pool(min_size=1, max_size=4)
    app_config.attach(AppConfigStore(pool))
    store = CachedOperationalStore(PostgresOperationalStore(pool), InMemoryCache())
    app = FastAPI()
    app.include_router(nimbus.router)
    app.state.services = AppServices(router=None, operational_store=store)
    await store.delete_setting(SETTING_KEY)
    await pool.execute("DELETE FROM admin_audit_log WHERE target_id = $1", SETTING_KEY)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(BASE)).status_code == 401
            client.headers["Authorization"] = "Bearer test-admin"
            body = SPEC | version(0) | {"instance_id": "gpu"}
            # A shared admin token by itself cannot retarget prompts and credentials.
            assert (await client.post(BASE, json=body)).status_code == 403
            confirm = AsyncMock()
            monkeypatch.setattr(nimbus, "ask_then_confirm_administrator", confirm)
            response = await client.post(BASE, json=body | {"password": "not-persisted"})
            assert response.status_code == 200, response.text
            confirm.assert_awaited_once()
            assert not response.json()["manager_applied"]
            assert "not-persisted" not in (await store.get_setting(SETTING_KEY))["value"]
            detail = (await client.get(BASE)).json()
            assert not detail["manager_reachable"]
            assert detail["instances"][0]["engine_url"] == "http://127.0.0.1:30000"
            assert detail["instances"][0]["state"] == "unknown"
            assert detail["instances"][0]["pid"] is None
            assert (
                await client.post(BASE, json=body | version(1) | {"instance_id": "other"})
            ).status_code == 422

            updates = await asyncio.gather(
                *(
                    client.put(f"{BASE}/gpu", json=SPEC | version(1) | {"label": label})
                    for label in ("writer1", "writer2")
                )
            )
            assert sorted(r.status_code for r in updates) == [200, 409]
            assert (await load_document(store))["revision"] == 2
            confirm.assert_awaited_once()  # label edits need no new proof
            for revision, action in enumerate(("start", "restart", "stop"), 2):
                if action == "stop":
                    assert (
                        await client.delete(f"{BASE}/gpu", params=version(revision))
                    ).status_code == 409
                    forced = await client.post(
                        f"{BASE}/gpu/stop", params=version(revision) | {"force": True}
                    )
                    assert forced.status_code == 422
                response = await client.post(f"{BASE}/gpu/{action}", params=version(revision))
                assert response.status_code == 200, response.text
                saved = (await load_document(store))["instances"]["gpu"]
                assert saved["enabled"] is (action != "stop")
            assert saved["restart_generation"] == 1
            stale = version(5) | {"expected_epoch": "123"}
            assert (await client.delete(f"{BASE}/gpu", params=stale)).status_code == 409
            # Neither an unreachable manager nor an older stop proves this process is gone.
            assert (await client.delete(f"{BASE}/gpu", params=version(5))).status_code == 409
            state = {"epoch": "0", "revision": 4, "instances": {"gpu": {"state": "stopped"}}}
            monkeypatch.setattr(nimbus, "manager_state", AsyncMock(return_value=state))
            assert (await client.delete(f"{BASE}/gpu", params=version(5))).status_code == 409
            state["revision"] = 5
            # A failed binding check must roll back the preceding settings CAS.
            with monkeypatch.context() as patch:
                patch.setattr(
                    nimbus_catalog,
                    "validate_instance_change",
                    AsyncMock(side_effect=HTTPException(409)),
                )
                assert (await client.delete(f"{BASE}/gpu", params=version(5))).status_code == 409
                assert (await load_document(store))["revision"] == 5
            assert (await client.delete(f"{BASE}/gpu", params=version(5))).status_code == 200
            assert (await load_document(store))["instances"] == {}
            assert (
                await pool.fetchval(
                    "SELECT count(*) FROM admin_audit_log WHERE target_id = $1", SETTING_KEY
                )
                == 6
            )
    finally:
        await store.delete_setting(SETTING_KEY)
        await pool.execute("DELETE FROM admin_audit_log WHERE target_id = $1", SETTING_KEY)
        await pool.close()
        get_settings.cache_clear()
