"""Managed Nimbus controls, local control socket and backup fencing."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from serving.config import app_config, nimbus_catalog, nimbus_instances
from serving.nimbus_manager.contract import lease_path
from serving.nimbus_manager.daemon import Manager
from serving.schemas_config import ConfigBackupPayload, ConfigBackupSiteSetting
from serving.servers.deps import AppServices
from serving.servers.routers.admin import config_backup, nimbus
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON

KEY = nimbus_instances.SETTING_KEY
BASE = "/admin/nimbus/instances"
SPEC = {
    "engine_url": "http://127.0.0.1:30000",
    "base_profile_json": NIMBUS_PROFILE_JSON,
}
DOC = {"epoch": "0", "revision": 7, "instances": {"gpu": SPEC}}


async def test_admin_listing_and_reconciliation_over_uds(monkeypatch):
    # Avoid the platform's sockaddr_un limit on long pytest paths.
    with TemporaryDirectory(dir="/tmp") as directory:
        monkeypatch.setenv("NIMBUS_RUNTIME_DIR", directory)
        monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
        monkeypatch.setenv("HF_TOKEN", "hf_test_nimbus")
        assert app_config.security_relevant("HF_TOKEN")
        store = SimpleNamespace(get_setting=AsyncMock(return_value={"value": json.dumps(DOC)}))
        monkeypatch.setattr(
            nimbus_catalog,
            "socket_models",
            lambda: {lease_path("gpu"): ["model"], "/external.sock": ["another"]},
        )
        app = FastAPI()
        app.state.services = AppServices(router=None, operational_store=store)
        app.include_router(nimbus.router)
        manager = Manager(Path(directory))
        runner = web.AppRunner(manager.app())
        await runner.setup()
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                assert (await client.get(BASE)).status_code == 401
                client.headers["Authorization"] = "Bearer test-admin"
                before = (await client.get(BASE)).json()
                assert before["runtime_dir"] == directory
                assert not before["manager_reachable"]
                assert before["instances"][0]["state"] == "unknown"
                assert before["external_sockets"] == [
                    {"path": "/external.sock", "models": ["another"]}
                ]
                await web.UnixSite(runner, str(Path(directory) / "manager.sock")).start()
                stale = (await client.get(BASE)).json()
                assert stale["manager_reachable"] and not stale["manager_applied"]
                await nimbus_instances.reconcile_manager(store)
                assert manager.token == "hf_test_nimbus"
                assert "hf_test_nimbus" not in manager.snapshot.read_text()
                response = await client.get(BASE)
                assert "hf_test_nimbus" not in response.text
                assert response.json()["manager_applied"]
                item = response.json()["instances"][0]
                assert item["state"] == "stopped"
                assert item["models"] == ["model"]
                store.get_setting.return_value = {"value": "invalid"}
                await nimbus_instances.reconcile_manager(store)
                assert manager.document["revision"] == 7
        finally:
            await runner.cleanup()


@pytest.mark.parametrize("with_nimbus", [True, False])
async def test_restore_fences_previous_workers_even_for_backup_without_instances(with_nimbus):
    assert config_backup._security_relevant_site_setting(KEY)
    row = ConfigBackupSiteSetting(key=KEY, value=json.dumps(DOC), value_type="json")
    old = {"key": KEY, "value": json.dumps(DOC | {"epoch": "123"})}
    store = SimpleNamespace(
        list_settings=AsyncMock(return_value=[old]),
        set_setting=AsyncMock(),
        delete_setting=AsyncMock(),
    )
    payload = ConfigBackupPayload(site_settings=[row] if with_nimbus else [])
    await config_backup._apply_operational_and_batch_stores(store, None, payload, "admin")
    store.delete_setting.assert_not_awaited()
    key, raw, kind, _ = store.set_setting.await_args.args
    assert (key, kind) == (KEY, "json")
    doc = nimbus_instances.decode_document(raw)
    assert int(doc["epoch"]) > 123
    assert bool(doc["instances"]) is with_nimbus


async def test_reject_bad_backup_and_metadata_endpoints():
    with pytest.raises(HTTPException) as error:
        config_backup._validate_site_setting(ConfigBackupSiteSetting(key=KEY, value="{}"))
    assert error.value.status_code == 400
    for field, value in (
        ("engine_url", "http://169.254.169.254"),
        ("kv_events_endpoint", "tcp://169.254.169.254:5557"),
    ):
        spec = {**SPEC, "kv_events_endpoint": None, field: value}
        with pytest.raises(HTTPException) as error:
            await nimbus.validate_upstreams(spec)
        assert error.value.status_code == 422


async def test_public_network_requires_explicit_public_kv_even_on_restore(monkeypatch):
    monkeypatch.setattr(nimbus, "private_upstreams_allowed", lambda: False)
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")
    spec = SPEC | {"engine_url": "https://1.1.1.1", "kv_events_endpoint": None}
    await nimbus.validate_upstreams(spec | {"kv_events_endpoint": "tcp://1.1.1.1:5557"})
    for kv in (None, "tcp://127.0.0.1:5557"):
        doc = DOC | {"instances": {"gpu": spec | {"kv_events_endpoint": kv}}}
        row = ConfigBackupSiteSetting(key=KEY, value=json.dumps(doc), value_type="json")
        with pytest.raises(HTTPException) as exc:
            await config_backup._plan_or_refuse(
                ConfigBackupPayload(site_settings=[row]), None, None
            )
        assert exc.value.status_code == 422
