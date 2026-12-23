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
from llm_nimbus.manager.contract import lease_path
from llm_nimbus.manager.daemon import Manager

from serving.config import app_config, nimbus_catalog, nimbus_instances
from serving.schemas_admin import SaveNimbusModelRequest
from serving.schemas_config import ConfigBackupPayload, ConfigBackupSiteSetting
from serving.servers.deps import AppServices
from serving.servers.routers.admin import config_backup, nimbus
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON
from tests.fixtures.provider_stats import app as admin_app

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
        row = {"value": json.dumps(DOC)}
        store = SimpleNamespace(
            get_setting=AsyncMock(side_effect=lambda key: row if key == KEY else None)
        )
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
                row["value"] = "invalid"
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


MANAGED = {
    "base_url": SPEC["engine_url"] + "/v1",
    "provider_model_id": "sglang-local",
    "spec": SPEC,
}
EXTERNAL = {
    "base_url": "http://127.0.0.1:31000",
    "provider_model_id": "sglang-external",
    "admission_lease_socket": "/tmp/external-nimbus.sock",
}


def _request(engines, **changes):
    return SaveNimbusModelRequest.model_validate(
        {
            "expected_epoch": "0",
            "expected_revision": 7,
            "expected_strategy": "nimbus",
            "strategy": "nimbus",
            "remote_strategy": "fixed",
            "cloud_ttft": {"fixed_ms": 150, "per_input_token_ms": 0.01},
            "engines": engines,
            **changes,
        }
    )


EMPTY = nimbus_instances.decode_document(None)


def test_managed_models_cannot_share_an_effective_kv_publisher():
    model, before = nimbus._model_change(
        "a", _request([MANAGED | {"spec": SPEC | {"enabled": True}}]), {}, EMPTY
    )
    other = SPEC | {"engine_url": "http://127.0.0.1:30001", "enabled": True}
    engine = MANAGED | {"base_url": other["engine_url"] + "/v1", "spec": other}
    with pytest.raises(ValueError, match="Duplicate Nimbus KV events endpoint"):
        nimbus._model_change("b", _request([engine]), {"a": model}, before)
    other["kv_events_endpoint"] = "tcp://127.0.0.1:5558"
    _, saved = nimbus._model_change("b", _request([engine]), {"a": model}, before)
    assert len(saved["instances"]) == 2


async def test_start_rejects_conflicting_kv_publisher_before_commit(monkeypatch):
    store = SimpleNamespace(transaction=AsyncMock())
    writer = nimbus._Writer(None, "admin", None, store)
    instances = {
        "gpu": SPEC | {"enabled": True},
        "second": SPEC
        | {"engine_url": "http://127.0.0.1:30001", "kv_events_endpoint": "tcp://127.0.0.1:5557"},
    }
    settings = {KEY: json.dumps(DOC | {"instances": instances})}
    monkeypatch.setattr(app_config, "attached_store", lambda: store)
    monkeypatch.setattr(nimbus, "_settings", AsyncMock(return_value=settings))
    with pytest.raises(HTTPException, match="Duplicate Nimbus KV events endpoint") as exc:
        await writer.change("second", "start", "0", 7)
    assert exc.value.status_code == 422
    store.transaction.assert_not_called()


def test_managed_engine_identity_cannot_be_reused_or_reassigned():
    model, doc = nimbus._model_change("m", _request([MANAGED]), {}, EMPTY)
    (managed,) = model["engines"]
    key = managed["instance_id"]
    assert len(key) == 16 and managed["admission_lease_socket"] == lease_path(key)
    assert set(doc["instances"]) == {key}
    ext_model, ext_doc = nimbus._model_change("ext", _request([EXTERNAL]), {"m": model}, doc)
    (external,) = ext_model["engines"]
    assert external["instance_id"] is None
    assert external["base_url"] == "http://127.0.0.1:31000/v1"
    both = {"m": model, "ext": ext_model}
    for owner, row in (
        ("m", managed | {"route_id": None}),
        ("m", managed | {"instance_id": None}),
        ("m", managed | {"admission_lease_socket": "/tmp/other.sock"}),
        ("m", managed | {"base_url": "http://127.0.0.1:2222"}),
        ("m", managed | {"spec": SPEC | {"engine_url": "http://127.0.0.1:2222"}}),
        ("ext", external | {"admission_lease_socket": "/tmp/different.sock"}),
        ("ext", external | {"spec": SPEC}),
    ):
        with pytest.raises((ValueError, HTTPException)):
            nimbus._model_change(owner, _request([row]), both, ext_doc)
    with pytest.raises(HTTPException, match="Unknown or reassigned"):
        nimbus._model_change("other", _request([managed]), both, ext_doc)


def test_managed_edits_preserve_restart_generation_and_cloud_only_keeps_process():
    model, before = nimbus._model_change("m", _request([MANAGED]), {}, EMPTY)
    engine = model["engines"][0]
    key = engine["instance_id"]
    before["instances"][key]["restart_generation"] = 8
    edit = engine | {"weight": 0.5, "spec": SPEC | {"policy": "lazy", "enabled": True}}
    inactive, after = nimbus._model_change(
        "m", _request([edit], strategy="fixed"), {"m": model}, before
    )
    assert not inactive["active"]
    assert inactive["engines"][0]["weight"] == 0.5
    assert after["instances"][key]["restart_generation"] == 8
    assert after["instances"][key]["enabled"]
    assert after["instances"][key]["policy"] == "lazy"
    assert before["instances"][key]["policy"] == "certified_commit"
    assert after["revision"] == before["revision"] + 1
    empty, removed = nimbus._model_change(
        "m", _request([], strategy="routewise", cloud_ttft=None), {"m": inactive}, after
    )
    assert not empty["active"] and not removed["instances"]


def test_reject_multiple_local_engines_per_model():
    with pytest.raises(ValueError):
        _request([MANAGED, EXTERNAL])
    with pytest.raises(ValueError):
        SaveNimbusModelRequest.model_validate(
            {
                "expected_epoch": "0",
                "expected_revision": 7,
                "strategy": "nimbus",
                "remote_strategy": "fixed",
                "cloud_ttft": {"fixed_ms": 150, "per_input_token_ms": 0.01},
                "engines": [MANAGED],
            }
        )


@pytest.mark.parametrize(
    "request_data",
    [
        _request([MANAGED], cloud_ttft=None),
        _request([EXTERNAL | {"admission_lease_socket": lease_path("gpu")}]),
        _request([EXTERNAL | {"admission_lease_socket": None}]),
        _request([MANAGED | {"spec": SPEC | {"engine_url": "http://localhost:30001"}}]),
    ],
)
def test_reject_missing_ttft_duplicate_engines_or_mismatched_bindings(request_data):
    with pytest.raises(ValueError):
        nimbus._model_change("m", request_data, {}, EMPTY)


async def test_inline_destination_confirmation_and_metadata_guard():
    model, doc = nimbus._model_change("m", _request([MANAGED]), {}, EMPTY)
    assert await nimbus._check_destinations(model, {}, doc, EMPTY)
    assert not await nimbus._check_destinations(model, model, doc, doc)
    (managed,) = model["engines"]
    changed = model | {"engines": [managed | {"api_key_id": "new"}]}
    assert await nimbus._check_destinations(changed, model, doc, doc)
    ext_model, ext_doc = nimbus._model_change("ext", _request([EXTERNAL]), {}, EMPTY)
    (external,) = ext_model["engines"]
    bad = ext_model | {"engines": [external | {"base_url": "http://169.254.169.254/v1"}]}
    with pytest.raises(HTTPException) as error:
        await nimbus._check_destinations(bad, {}, ext_doc, EMPTY)
    assert error.value.status_code == 422


async def test_switching_away_from_nimbus_skips_dns_on_unchanged_dead_engine(monkeypatch):
    dead_spec = SPEC | {"engine_url": "http://dead-gpu.internal:30000"}
    dead_managed = MANAGED | {
        "base_url": "http://dead-gpu.internal:30000",
        "spec": dead_spec,
    }
    model, doc = nimbus._model_change("m", _request([dead_managed]), {}, EMPTY)

    async def fail_dns(url: str) -> None:
        raise HTTPException(422, f"DNS failed for {url}")

    monkeypatch.setattr(nimbus, "_validate_base_url", fail_dns)
    # New engine fails DNS check as expected.
    with pytest.raises(HTTPException, match="DNS failed"):
        await nimbus._check_destinations(model, {}, doc, EMPTY)
    # Switching away to Fixed with unchanged engine skips live DNS so failover works.
    inactive = model | {"active": False}
    assert not await nimbus._check_destinations(inactive, model, doc, doc)
    # Changing KV endpoint still revalidates DNS.
    key = next(iter(doc["instances"]))
    moved_kv = {
        **doc,
        "instances": {
            key: doc["instances"][key] | {"kv_events_endpoint": "tcp://dead-gpu.internal:5558"}
        },
    }
    with pytest.raises(HTTPException, match="DNS failed"):
        await nimbus._check_destinations(model, model, moved_kv, doc)


async def test_nimbus_decisions_require_admin_and_validate_window():
    path = "/admin/nimbus/decisions"
    transport = ASGITransport(app=admin_app(authenticated=False))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get(path, params={"model_id": "model"})).status_code == 401
    pool = AsyncMock()
    pool.fetch.return_value = []
    async with AsyncClient(
        transport=ASGITransport(app=admin_app(pool)), base_url="http://test"
    ) as client:
        for params in ({}, {"model_id": ""}, {"model_id": "model", "range": "1y"}):
            assert (await client.get(path, params=params)).status_code == 422
        pool.fetch.assert_not_awaited()
        response = await client.get(path, params={"model_id": "org/model"})
        assert response.json() == {
            "model_id": "org/model",
            "range": "24h",
            "bucket_seconds": 3600,
            "local": 0,
            "remote": 0,
            "buckets": [],
        }
