"""Runtime engines can never become standalone, unleased candidates."""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from serving.config import nimbus_routes as routes
from serving.nimbus_manager.contract import lease_path
from tests.fixtures.nimbus import nimbus_backup_setting

EMPTY = {"instances": {}}
MANAGED = {"instances": {"gpu": {"engine_url": "http://127.0.0.1:30000"}}}


def _models(*, managed=False):
    return json.loads(nimbus_backup_setting(instance_id="gpu" if managed else None)["value"])


async def test_unset_only_means_empty():
    store = SimpleNamespace(get_setting=AsyncMock(return_value=None))
    assert await routes.load(store) == {}
    store.get_setting.assert_awaited_once_with("nimbus_model_routes")
    store.get_setting.return_value = nimbus_backup_setting()
    assert await routes.load(store) == _models()
    for raw in ("", "null", "[]", "{"):
        with pytest.raises(ValueError):
            routes.decode(raw)


@pytest.mark.parametrize(
    "change",
    [
        {"active": "false"},
        {"cloud_ttft": None},
        {"cloud_ttft": {"fixed_ms": 100}},
        {"cloud_ttft": {"fixed_ms": 10, "per_input_token_ms": float("inf")}},
        {"cloud_max_input_tokens": 0},
        {"cloud_max_input_tokens": True},
        {"remote_strategy": "nimbus"},
        {"spec": {}},
        {
            "engines": [
                _models()["chat"]["engines"][0],
                _models()["chat"]["engines"][0]
                | {
                    "route_id": "nimbus-0123456789abcdee",
                    "base_url": "http://127.0.0.1:30001/v1",
                    "admission_lease_socket": "/tmp/other.sock",
                },
            ]
        },
    ],
)
def test_required_cloud_params_and_strict_types(change):
    model = _models()["chat"]
    with pytest.raises(ValueError):
        routes.decode(json.dumps({"chat": model | change}))
    model.update(active=False, cloud_ttft=None)
    assert routes.decode(json.dumps({"chat": model}))["chat"]["cloud_ttft"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"route_id": "not-a-nimbus-id"},
        {"weight": -1},
        {"weight": float("nan")},
        {"disabled": "false"},
        {"admission_lease_socket": "relative.sock"},
        {"admission_lease_socket": lease_path("managed")},
        {"base_url": "https://user:pass@engine/v1"},
        {"instance_id": "gpu"},
        {"api_key": "never persist raw credentials"},
    ],
)
def test_malformed_route_is_not_recovered_as_a_direct_engine(change):
    data = _models()
    data["chat"]["engines"][0].update(change)
    with pytest.raises(ValueError):
        routes.decode(json.dumps(data))


def test_duplicate_engines_and_disguised_managed_sockets(tmp_path, monkeypatch):
    models = _models()
    engine = models["chat"]["engines"][0]
    conflict = dict(
        engine,
        route_id="nimbus-0123456789abcdee",
        admission_lease_socket="/tmp/other.sock",
    )
    with pytest.raises(ValueError, match="Duplicate"):
        routes.validate_bindings(
            models | {"other": models["chat"] | {"engines": [conflict]}}, EMPTY
        )
    with pytest.raises(ValueError, match="External route"):
        routes.validate_bindings(models, MANAGED)
    assert routes.address("https://EXAMPLE.org.:443/other") == routes.address("https://example.org")
    monkeypatch.setenv("NIMBUS_RUNTIME_DIR", str(tmp_path / "managed"))
    alias = tmp_path / "other.sock"
    alias.symlink_to(lease_path("gpu"))
    engine["admission_lease_socket"] = str(alias)
    with pytest.raises(ValueError, match="managed Nimbus"):
        routes.validate_bindings(models, EMPTY)


def test_backup_cannot_detach_move_or_repurpose_an_instance():
    models = _models(managed=True)
    routes.validate_bindings(models, MANAGED)
    with pytest.raises(ValueError, match="mismatched"):
        routes.validate_bindings(models, EMPTY)
    with pytest.raises(ValueError, match="Remove the stopped"):
        routes.validate_transition(models, {}, MANAGED, MANAGED)
    with pytest.raises(ValueError, match="reassign"):
        routes.validate_transition(models, {"other": models["chat"]}, MANAGED, MANAGED)
    moved = deepcopy(models)
    moved["chat"]["engines"][0]["base_url"] = "http://localhost:30001/v1"
    document = {"instances": {"gpu": {"engine_url": "http://localhost:30001"}}}
    with pytest.raises(ValueError, match="engine URL"):
        routes.validate_transition(models, moved, MANAGED, document)
    models["chat"].update(active=False)
    routes.validate_transition(models, {}, MANAGED, EMPTY)
