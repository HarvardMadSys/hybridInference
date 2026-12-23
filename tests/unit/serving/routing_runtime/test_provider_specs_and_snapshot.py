"""Unit tests for extracted provider specs, Nimbus stop guard, and routing snapshots."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from serving.adapters import dynamic_keys, provider_registry
from serving.config import app_config, nimbus_instances, nimbus_routes, revisions
from serving.routing_runtime.errors import (
    RoutesNotResolvedError,
    RoutingConflictError,
    RoutingUnavailableError,
)
from serving.routing_runtime.provider_specs import (
    config_managed_provider_names,
    config_route_provider_labels,
    configured_provider_specs,
    warn_of_custom_providers_under_reserved_names,
)
from serving.routing_runtime.snapshot import RoutingModelSnapshot
from serving.storage.base import ProviderDefinitionRow
from tests.fixtures.application_documents import seed_models
from tests.fixtures.nimbus import nimbus_backup_setting


@pytest.fixture(autouse=True)
def _clean_registries(monkeypatch):
    monkeypatch.delenv("MODEL_CATALOG", raising=False)
    app_config.reset_state()
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)
    yield
    app_config.reset_state()
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)


def test_configured_provider_specs_skips_invalid_entries_and_parses_metadata(tmp_path, monkeypatch):
    catalog_file = tmp_path / "models.yaml"
    catalog_file.write_text(
        """
models:
  - id: broken-model
    provider: openai_compat
    route:
      - kind: openrouter[bad!!pin]
        base_url: https://openrouter.ai/api/v1
  - id: good-model
    provider: deepseek
    route:
      - kind: vllm
        provider: lab-gpu
        provider_display_name: Lab GPU
        base_url: ${LAB_URL:-http://127.0.0.1:8009/v1}
      - kind: openai_compat
        base_url: https://custom.example/v1
        route_metadata:
          key_provider: custom-pool
      - kind: openrouter[parasail]
        base_url: https://openrouter.ai/api/v1
""",
        encoding="utf-8",
    )
    seed_models(monkeypatch, catalog_file)

    specs = configured_provider_specs()
    assert "lab-gpu" in specs
    assert specs["lab-gpu"].default_base_url == "http://127.0.0.1:8009/v1"
    assert specs["lab-gpu"].display_name == "Lab GPU"
    assert specs["lab-gpu"].from_route_label is True
    assert specs["custom-pool"].reserved is False
    assert specs["openrouter"].model_ids == frozenset({"good-model"})
    assert config_route_provider_labels(specs) == {"lab-gpu"}
    assert "lab-gpu" in config_managed_provider_names(specs)
    assert "custom-pool" not in config_managed_provider_names(specs)


def test_warn_of_custom_providers_under_reserved_names_logs_and_returns_names(caplog):
    now = datetime(2026, 12, 1, tzinfo=UTC)
    provider_registry.register_provider_definition(
        ProviderDefinitionRow(
            provider="deepseek",
            display_name="Custom DeepSeek",
            adapter_kind="openai_compat",
            default_base_url="https://custom.example/v1",
            status="active",
            created_at=now,
            updated_at=now,
        )
    )
    with caplog.at_level("WARNING"):
        warned = warn_of_custom_providers_under_reserved_names()
    assert warned == ["deepseek"]
    assert "deepseek" in caplog.text


async def test_nimbus_require_stopped_enforces_disabled_and_matching_stopped_state():
    doc = {
        "epoch": "e1",
        "revision": 3,
        "instances": {
            "gpu-1": {"enabled": True},
            "gpu-2": {"enabled": False},
        },
    }
    await nimbus_instances.require_stopped(doc, set())

    with pytest.raises(RoutingConflictError, match="Stop the Nimbus instances") as exc:
        await nimbus_instances.require_stopped(doc, {"gpu-1"})
    assert exc.value.status_code == 409

    for state in (
        None,
        {"epoch": "e1", "revision": 2, "instances": {"gpu-2": {"state": "stopped"}}},
        {"epoch": "e1", "revision": 3, "instances": {"gpu-2": {"state": "draining"}}},
    ):
        with pytest.raises(RoutingConflictError, match="Wait for the Nimbus manager") as exc:
            await nimbus_instances.require_stopped(
                doc,
                {"gpu-2"},
                state_reader=AsyncMock(return_value=state),
            )
        assert exc.value.status_code == 409

    stopped = {"epoch": "e1", "revision": 3, "instances": {"gpu-2": {"state": "stopped"}}}
    await nimbus_instances.require_stopped(
        doc,
        {"gpu-2"},
        state_reader=AsyncMock(return_value=stopped),
    )


async def test_snapshot_from_op_store_orders_priced_candidates_and_decodes_settings():
    nimbus_setting = nimbus_backup_setting("m1")
    op_store = SimpleNamespace(
        list_provider_route_candidates_for_model=AsyncMock(
            return_value=[
                {"model_id": "m1", "route_id": "r-no-price", "pricing": None},
                {
                    "model_id": "m1",
                    "route_id": "r-priced",
                    "pricing": {"prompt": "0.1", "completion": "0.2"},
                },
            ]
        ),
        list_provider_route_configs_for_model=AsyncMock(
            return_value=[{"model_id": "m1", "route_id": "r-cfg", "base_url": "https://a.example"}]
        ),
        list_route_capability_overrides_for_model=AsyncMock(
            return_value=[{"model_id": "m1", "route_id": "r-cfg", "capabilities": {}}]
        ),
        list_settings=AsyncMock(
            return_value=[
                {"key": "model_router_strategy:m1", "value": "routewise"},
                {"key": "model_required_role:m1", "value": "admin"},
                {"key": nimbus_routes.SETTING_KEY, "value": nimbus_setting["value"]},
            ]
        ),
    )

    snap = await RoutingModelSnapshot.from_op_store(op_store, "m1")
    assert snap.model_id == "m1"
    assert [row["route_id"] for row in snap.candidates] == ["r-priced", "r-no-price"]
    assert snap.settings["model_router_strategy:m1"] == "routewise"
    assert snap.settings["model_required_role:m1"] == "admin"
    decoded_nimbus = nimbus_routes.decode(snap.settings[nimbus_routes.SETTING_KEY])
    assert decoded_nimbus["m1"]["active"] is True

    err = RoutesNotResolvedError(
        "m1",
        [("r1", SimpleNamespace(detail="dns timeout"))],
        nimbus_only=True,
    )
    assert err.nimbus_only is True
    assert str(err) == "model 'm1' waits for these routes' hosts to resolve: 'r1' (dns timeout)"


async def test_routing_model_snapshot_detaches_resolvers_and_fences_conflicts(monkeypatch):
    conn = AsyncMock()
    conn.fetch = AsyncMock(
        side_effect=[
            [{"key": "model_router_strategy:m1", "value": "fixed"}],
            [{"model_id": "m1", "revision": 3}],
        ]
    )

    @asynccontextmanager
    async def _tx(**kwargs):
        assert kwargs == {"isolation": "repeatable_read", "readonly": True}
        yield

    conn.transaction = _tx

    @asynccontextmanager
    async def _connection():
        yield conn

    store = SimpleNamespace(connection=_connection)
    bound = SimpleNamespace(
        list_weight_overrides_for_model=AsyncMock(
            return_value=[{"endpoint_id": "m1:e1", "weight": 2.5}]
        ),
        list_all_provider_route_states=AsyncMock(
            return_value=[{"model_id": "m1", "route_id": "r1", "disabled": True, "removed": False}]
        ),
        list_disabled_providers=AsyncMock(return_value=[{"provider": "chutes"}]),
        list_provider_route_configs_for_model=AsyncMock(return_value=[]),
        list_provider_route_candidates_for_model=AsyncMock(return_value=[]),
        list_route_capability_overrides_for_model=AsyncMock(return_value=[]),
    )
    op_store = SimpleNamespace(on_connection=lambda c: bound)

    v1 = revisions.SourceVersion("epoch-1", 10)
    monkeypatch.setattr(revisions, "read_version", AsyncMock(return_value=(v1, {})))

    snap = await RoutingModelSnapshot.read(store, op_store, "m1")
    assert snap.version == v1
    assert snap.scope == {"m1": 3}
    assert snap.weights._store is None
    assert snap.states._store is None
    assert snap.providers._store is None
    assert snap.weights.get_snapshot_for_model("m1") == {"m1:e1": 2.5}
    assert snap.states.is_excluded("m1", "r1") is True
    assert snap.providers.is_disabled("chutes") is True

    # Stale scope triggers 409 RoutingConflictError.
    v2 = revisions.SourceVersion("epoch-1", 11)
    monkeypatch.setattr(revisions, "lock_version", AsyncMock(return_value=(v2, {})))
    conn.fetch = AsyncMock(return_value=[{"model_id": "m1", "revision": 4}])
    with pytest.raises(RoutingConflictError, match="Routing changed") as conflict:
        await snap.lock_for_write(conn)
    assert conflict.value.status_code == 409

    # Missing revision during read maps to 503 RoutingUnavailableError.
    monkeypatch.setattr(revisions, "read_version", AsyncMock(return_value=(None, {})))
    with pytest.raises(RoutingUnavailableError, match="Could not read") as unavailable:
        await RoutingModelSnapshot.read(store, op_store, "m1")
    assert unavailable.value.status_code == 503
