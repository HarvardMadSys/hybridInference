"""The Admin provider-routes app: a signed-in admin client, a compat adapter and an
on-demand-only route.

``admin_client`` is a fixture; ``tests/unit/serving/servers/routers/admin/conftest.py``
offers it to that directory, where a module's own ``admin_client`` still wins.

They lived in ``tests/unit/serving/servers/routers/admin/test_admin_provider_routes.py``, which other test modules imported. Imported from a
test module, the helpers loaded a second copy of it; from here there is one.
"""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime
from functools import partial
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from routing.routewise.router import RouteWiseRouter
from serving.adapters import ModelConfig, OpenAICompatAdapter, dynamic_keys
from serving.adapters.upstream_limiter import resolve_deployment_classification
from serving.config import app_config
from serving.servers.deps import AppServices
from serving.servers.registry import _make_adapter
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import provider_routes
from tests.fixtures.app_config_store import RoutingConfigStore
from tests.fixtures.provider_key_states import ProviderKeyStates

AUTH = {"Authorization": "Bearer test-admin"}

_DELETED = object()

OPENROUTER_ENDPOINT_PAYLOAD = {
    "data": {
        "endpoints": [
            {
                "provider_name": "DeepInfra",
                "tag": "deepinfra/fp8",
                "pricing": {
                    "prompt": "0.00000015",
                    "completion": "0.00000115",
                    "input_cache_read": "0.00000003",
                },
            },
            {
                "provider_name": "Parasail",
                "tag": "parasail/fp8",
                "pricing": {
                    "prompt": "0.0000003",
                    "completion": "0.0000012",
                    "input_cache_read": "0.00000003",
                },
            },
            {
                "provider_name": "MiniMax",
                "tag": "minimax/fp8",
                "pricing": {
                    "prompt": "0.0000003",
                    "completion": "0.0000012",
                    "input_cache_read": "0.00000003",
                },
            },
            {
                "provider_name": "MiniMax",
                "tag": "minimax/highspeed",
                "pricing": {
                    "prompt": "0.0000006",
                    "completion": "0.0000024",
                    "input_cache_read": "0.00000006",
                },
            },
        ]
    }
}


def _compat_adapter(
    *,
    model_id: str = "minimax-fast",
    provider: str,
    endpoint_id: str,
    base_url: str,
    provider_model_id: str,
    provider_type: str = "on_demand",
    quota_pool: str | None = None,
    quota_source: dict | None = None,
    quota: dict | None = None,
    concurrency_pool: str | None = None,
    concurrency: dict | None = None,
):
    return OpenAICompatAdapter(
        ModelConfig(
            id=model_id,
            name=model_id,
            provider=provider,
            base_url=base_url,
            api_keys=[f"{provider}-env-key-1234567890"],
            provider_model_id=provider_model_id,
            endpoint_id=endpoint_id,
            provider_type=provider_type,
            route_metadata={"provider_type": provider_type},
            quota_pool=quota_pool,
            quota_source=quota_source,
            quota=quota,
            concurrency_pool=concurrency_pool,
            concurrency=concurrency,
        )
    )


def _openrouter_deepinfra_adapter():
    return _make_adapter(
        "openrouter[deepinfra]",
        {
            "id": "minimax-fast",
            "name": "minimax-fast",
            "provider": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": None,
            "api_keys": ["openrouter-env-key-1234567890"],
            "provider_model_id": "minimax/minimax-m2.5",
            "endpoint_id": "minimax-fast:openrouter[deepinfra]-api",
            "provider_type": "on_demand",
        },
    )


def _register_on_demand_only_route(route_executor, model_id: str = "on-demand-only") -> None:
    adapter = _compat_adapter(
        model_id=model_id,
        provider="openrouter",
        endpoint_id=f"{model_id}:openrouter-api",
        base_url="https://openrouter.ai/api/v1",
        provider_model_id="openai/gpt-oss-20b",
    )
    route_executor.register_route(model_id, [(adapter, 1.0)])


def _build_stateful_op_store() -> MagicMock:
    """Create a mock OperationalStore whose writes persist across post-commit reconciles.

    Every method stays an ``AsyncMock`` so tests can still assert calls and assign
    ``.return_value``; assigning a new ``.return_value`` object resets prior
    in-memory writes for that table while subsequent writes overlay on top.
    """
    op_store = MagicMock()
    tick = 0

    def _next_now() -> datetime:
        nonlocal tick
        tick += 1
        return datetime(2026, 12, 1, 0, 0, 0, tick, tzinfo=UTC)

    # --- provider_route_configs ------------------------------------------------
    config_writes: dict[tuple[str, str], dict | object] = {}
    config_rv_ids: dict[str, int] = {}

    def _sync_config_rv() -> None:
        m_id = id(op_store.list_provider_route_configs_for_model.return_value)
        a_id = id(op_store.list_all_provider_route_configs.return_value)
        if config_rv_ids.get("model") != m_id or config_rv_ids.get("all") != a_id:
            if config_rv_ids:
                config_writes.clear()
            config_rv_ids["model"] = m_id
            config_rv_ids["all"] = a_id

    def _merged_configs(base_rows: list[dict], model_id: str | None = None) -> list[dict]:
        _sync_config_rv()
        merged: dict[tuple[str, str], dict] = {}
        for row in base_rows or []:
            key = (str(row["model_id"]), str(row["route_id"]))
            if model_id is None or key[0] == model_id:
                merged[key] = dict(row)
        for key, value in config_writes.items():
            if model_id is not None and key[0] != model_id:
                continue
            if value is _DELETED:
                merged.pop(key, None)
            else:
                merged[key] = dict(value)  # type: ignore[arg-type]
        return [merged[k] for k in sorted(merged)]

    async def list_configs_for_model(model_id: str) -> list[dict]:
        base = list(op_store.list_provider_route_configs_for_model.return_value or [])
        if not base:
            base = list(op_store.list_all_provider_route_configs.return_value or [])
        return _merged_configs(base, model_id=model_id)

    async def list_all_configs() -> list[dict]:
        base = list(op_store.list_all_provider_route_configs.return_value or [])
        if not base:
            base = list(op_store.list_provider_route_configs_for_model.return_value or [])
        return _merged_configs(base, model_id=None)

    async def upsert_config(
        model_id,
        route_id,
        provider,
        openrouter_sort,
        base_url,
        api_key_id,
        provider_model_id,
        quota_limit,
        concurrency_limit,
        updated_by,
        deployment_type=None,
        deployment_type_inferred=False,
    ):
        _sync_config_rv()
        resolved_dep, resolved_inf = (
            resolve_deployment_classification(
                deployment_type, base_url, inferred=deployment_type_inferred
            )
            if deployment_type is not None
            else (None, bool(deployment_type_inferred))
        )
        config_writes[(model_id, route_id)] = {
            "model_id": model_id,
            "route_id": route_id,
            "provider": provider,
            "openrouter_sort": openrouter_sort,
            "base_url": base_url,
            "api_key_id": api_key_id,
            "provider_model_id": provider_model_id,
            "quota_limit": quota_limit,
            "concurrency_limit": concurrency_limit,
            "deployment_type": resolved_dep,
            "deployment_type_inferred": resolved_inf,
            "updated_at": _next_now(),
            "updated_by": updated_by,
        }

    async def delete_config(model_id: str, route_id: str) -> bool:
        _sync_config_rv()
        config_writes[(model_id, route_id)] = _DELETED
        return True

    op_store.list_provider_route_configs_for_model = AsyncMock(
        return_value=[], side_effect=list_configs_for_model
    )
    op_store.list_all_provider_route_configs = AsyncMock(
        return_value=[], side_effect=list_all_configs
    )
    op_store.upsert_provider_route_config = AsyncMock(side_effect=upsert_config)
    op_store.delete_provider_route_config = AsyncMock(return_value=True, side_effect=delete_config)
    _sync_config_rv()

    # --- provider_route_candidates --------------------------------------------
    candidate_writes: dict[tuple[str, str], dict | object] = {}
    candidate_rv_ids: dict[str, int] = {}

    def _sync_candidate_rv() -> None:
        m_id = id(op_store.list_provider_route_candidates_for_model.return_value)
        a_id = id(op_store.list_all_provider_route_candidates.return_value)
        if candidate_rv_ids.get("model") != m_id or candidate_rv_ids.get("all") != a_id:
            if candidate_rv_ids:
                candidate_writes.clear()
            candidate_rv_ids["model"] = m_id
            candidate_rv_ids["all"] = a_id

    def _merged_candidates(base_rows: list[dict], model_id: str | None = None) -> list[dict]:
        _sync_candidate_rv()
        merged: dict[tuple[str, str], dict] = {}
        for row in base_rows or []:
            key = (str(row["model_id"]), str(row["route_id"]))
            if model_id is None or key[0] == model_id:
                merged[key] = dict(row)
        for key, value in candidate_writes.items():
            if model_id is not None and key[0] != model_id:
                continue
            if value is _DELETED:
                merged.pop(key, None)
            else:
                merged[key] = dict(value)  # type: ignore[arg-type]
        return [merged[k] for k in sorted(merged)]

    async def list_candidates_for_model(model_id: str) -> list[dict]:
        base = list(op_store.list_provider_route_candidates_for_model.return_value or [])
        if not base:
            base = list(op_store.list_all_provider_route_candidates.return_value or [])
        return _merged_candidates(base, model_id=model_id)

    async def list_all_candidates() -> list[dict]:
        base = list(op_store.list_all_provider_route_candidates.return_value or [])
        if not base:
            base = list(op_store.list_provider_route_candidates_for_model.return_value or [])
        return _merged_candidates(base, model_id=None)

    async def upsert_candidate(
        model_id,
        route_id,
        route_type,
        provider,
        openrouter_sort,
        base_url,
        api_key_id,
        provider_model_id,
        quota_limit,
        concurrency_limit,
        weight,
        pricing,
        capabilities,
        updated_by,
        deployment_type=None,
        endpoint_id=None,
        deployment_type_inferred=False,
    ):
        _sync_candidate_rv()
        resolved_dep, resolved_inf = resolve_deployment_classification(
            deployment_type, base_url, inferred=deployment_type_inferred
        )
        candidate_writes[(model_id, route_id)] = {
            "model_id": model_id,
            "route_id": route_id,
            "route_type": route_type,
            "provider": provider,
            "openrouter_sort": openrouter_sort,
            "base_url": base_url,
            "api_key_id": api_key_id,
            "provider_model_id": provider_model_id,
            "quota_limit": quota_limit,
            "concurrency_limit": concurrency_limit,
            "weight": weight,
            "pricing": json.dumps(pricing) if isinstance(pricing, dict) else pricing,
            "capabilities": (
                json.dumps(capabilities) if isinstance(capabilities, dict) else capabilities
            ),
            "deployment_type": resolved_dep,
            "deployment_type_inferred": resolved_inf,
            "endpoint_id": endpoint_id,
            "updated_at": _next_now(),
            "updated_by": updated_by,
        }

    async def update_candidate(
        model_id,
        route_id,
        *,
        expected_updated_at,
        provider,
        openrouter_sort,
        base_url,
        api_key_id,
        provider_model_id,
        quota_limit,
        concurrency_limit,
        pricing,
        deployment_type,
        endpoint_id,
        previous_endpoint_id,
        updated_by,
        deployment_type_inferred=False,
    ):
        _sync_candidate_rv()
        existing_rows = _merged_candidates(
            list(op_store.list_provider_route_candidates_for_model.return_value or [])
            or list(op_store.list_all_provider_route_candidates.return_value or []),
            model_id=model_id,
        )
        current = next((r for r in existing_rows if r["route_id"] == route_id), None)
        if current is None or current.get("updated_at") != expected_updated_at:
            return None
        resolved_dep, resolved_inf = resolve_deployment_classification(
            deployment_type, base_url, inferred=deployment_type_inferred
        )
        updated = {
            **current,
            "provider": provider,
            "openrouter_sort": openrouter_sort,
            "base_url": base_url,
            "api_key_id": api_key_id,
            "provider_model_id": provider_model_id,
            "quota_limit": quota_limit,
            "concurrency_limit": concurrency_limit,
            "pricing": json.dumps(pricing) if isinstance(pricing, dict) else pricing,
            "deployment_type": resolved_dep,
            "deployment_type_inferred": resolved_inf,
            "endpoint_id": endpoint_id,
            "updated_at": _next_now(),
            "updated_by": updated_by,
        }
        candidate_writes[(model_id, route_id)] = updated
        if (
            previous_endpoint_id
            and endpoint_id
            and previous_endpoint_id != endpoint_id
            and (model_id, previous_endpoint_id) in weight_writes
        ):
            weight_writes[(model_id, endpoint_id)] = weight_writes.pop(
                (model_id, previous_endpoint_id)
            )
        return dict(updated)

    async def delete_candidate(model_id: str, route_id: str) -> bool:
        _sync_candidate_rv()
        candidate_writes[(model_id, route_id)] = _DELETED
        return True

    async def delete_candidate_with_config(model_id: str, route_id: str) -> bool:
        _sync_candidate_rv()
        _sync_config_rv()
        candidate_writes[(model_id, route_id)] = _DELETED
        config_writes[(model_id, route_id)] = _DELETED
        route_state_writes[(model_id, route_id)] = _DELETED
        return True

    op_store.list_provider_route_candidates_for_model = AsyncMock(
        return_value=[], side_effect=list_candidates_for_model
    )
    op_store.list_all_provider_route_candidates = AsyncMock(
        return_value=[], side_effect=list_all_candidates
    )
    op_store.upsert_provider_route_candidate = AsyncMock(side_effect=upsert_candidate)
    op_store.update_provider_route_candidate = AsyncMock(side_effect=update_candidate)
    op_store.delete_provider_route_candidate = AsyncMock(
        return_value=True, side_effect=delete_candidate
    )
    op_store.delete_provider_route_candidate_with_config = AsyncMock(
        return_value=True, side_effect=delete_candidate_with_config
    )
    _sync_candidate_rv()

    # --- site_settings ---------------------------------------------------------
    setting_writes: dict[str, dict | object] = {}
    setting_rv_ids: dict[str, int] = {}

    def _sync_setting_rv() -> None:
        l_id = id(op_store.list_settings.return_value)
        g_id = id(op_store.get_setting.return_value)
        if setting_rv_ids.get("list") != l_id or setting_rv_ids.get("get") != g_id:
            if setting_rv_ids:
                setting_writes.clear()
            setting_rv_ids["list"] = l_id
            setting_rv_ids["get"] = g_id

    async def list_settings_impl() -> list[dict]:
        _sync_setting_rv()
        merged: dict[str, dict] = {}
        for row in op_store.list_settings.return_value or []:
            merged[str(row["key"])] = dict(row)
        for key, value in setting_writes.items():
            if value is _DELETED:
                merged.pop(key, None)
            else:
                merged[key] = dict(value)  # type: ignore[arg-type]
        return [merged[k] for k in sorted(merged)]

    async def get_setting_impl(key: str) -> dict | None:
        _sync_setting_rv()
        if key in setting_writes:
            val = setting_writes[key]
            return None if val is _DELETED else dict(val)  # type: ignore[arg-type]
        for row in op_store.list_settings.return_value or []:
            if str(row["key"]) == key:
                return dict(row)
        rv = op_store.get_setting.return_value
        if isinstance(rv, dict):
            if "key" not in rv or rv["key"] == key:
                return dict(rv)
            return None
        return rv

    async def set_setting_impl(key: str, value: str, value_type: str, updated_by: str | None):
        _sync_setting_rv()
        setting_writes[key] = {
            "key": key,
            "value": value,
            "value_type": value_type,
            "updated_by": updated_by,
            "updated_at": _next_now(),
        }

    async def delete_setting_impl(key: str) -> bool:
        _sync_setting_rv()
        setting_writes[key] = _DELETED
        return True

    op_store.list_settings = AsyncMock(return_value=[], side_effect=list_settings_impl)
    op_store.get_setting = AsyncMock(return_value=None, side_effect=get_setting_impl)
    op_store.set_setting = AsyncMock(side_effect=set_setting_impl)
    op_store.delete_setting = AsyncMock(return_value=True, side_effect=delete_setting_impl)
    _sync_setting_rv()

    # --- provider_route_states -------------------------------------------------
    route_state_writes: dict[tuple[str, str], dict | object] = {}
    state_rv_id = [0]

    def _sync_state_rv() -> None:
        s_id = id(op_store.list_all_provider_route_states.return_value)
        if state_rv_id[0] != s_id:
            if state_rv_id[0] != 0:
                route_state_writes.clear()
            state_rv_id[0] = s_id

    async def list_all_route_states() -> list[dict]:
        _sync_state_rv()
        merged: dict[tuple[str, str], dict] = {}
        for row in op_store.list_all_provider_route_states.return_value or []:
            merged[(str(row["model_id"]), str(row["route_id"]))] = dict(row)
        for key, value in route_state_writes.items():
            if value is _DELETED:
                merged.pop(key, None)
            else:
                merged[key] = dict(value)  # type: ignore[arg-type]
        return [merged[k] for k in sorted(merged)]

    async def set_route_state(
        model_id,
        route_id,
        *,
        disabled,
        removed,
        updated_by,
        expected_disabled=None,
        expected_removed=None,
    ) -> bool:
        _sync_state_rv()
        if expected_disabled is not None:
            current_rows = {
                (r["model_id"], r["route_id"]): r for r in await list_all_route_states()
            }
            row = current_rows.get((model_id, route_id))
            stored = (bool(row["disabled"]), bool(row["removed"])) if row else (False, False)
            if stored != (bool(expected_disabled), bool(expected_removed)):
                return False
        if not disabled and not removed:
            route_state_writes[(model_id, route_id)] = _DELETED
            return True
        route_state_writes[(model_id, route_id)] = {
            "model_id": model_id,
            "route_id": route_id,
            "disabled": bool(disabled),
            "removed": bool(removed),
            "updated_by": updated_by,
        }
        return True

    async def list_route_states_for_model(model_id: str) -> list[dict]:
        return [
            row
            for row in await op_store.list_all_provider_route_states()
            if str(row.get("model_id")) == model_id
        ]

    op_store.list_all_provider_route_states = AsyncMock(
        return_value=[], side_effect=list_all_route_states
    )
    op_store.list_provider_route_states_for_model = AsyncMock(
        return_value=[], side_effect=list_route_states_for_model
    )
    op_store.set_provider_route_state = AsyncMock(return_value=True, side_effect=set_route_state)
    _sync_state_rv()

    # --- weight_overrides ------------------------------------------------------
    weight_writes: dict[tuple[str, str], dict | object] = {}
    weight_rv_id = [0]

    def _sync_weight_rv() -> None:
        w_id = id(op_store.list_weight_overrides_for_model.return_value)
        if weight_rv_id[0] != w_id:
            if weight_rv_id[0] != 0:
                weight_writes.clear()
            weight_rv_id[0] = w_id

    async def list_weights_for_model(model_id: str) -> list[dict]:
        _sync_weight_rv()
        merged: dict[tuple[str, str], dict] = {}
        for row in op_store.list_weight_overrides_for_model.return_value or []:
            row_model = str(row.get("model_id", model_id))
            if row_model == model_id:
                merged[(row_model, str(row["endpoint_id"]))] = dict(row)
        for key, value in weight_writes.items():
            if key[0] != model_id:
                continue
            if value is _DELETED:
                merged.pop(key, None)
            else:
                merged[key] = dict(value)  # type: ignore[arg-type]
        return [merged[k] for k in sorted(merged)]

    async def upsert_weight(model_id: str, endpoint_id: str, weight: float, updated_by: str | None):
        _sync_weight_rv()
        weight_writes[(model_id, endpoint_id)] = {
            "model_id": model_id,
            "endpoint_id": endpoint_id,
            "weight": float(weight),
            "updated_by": updated_by,
        }

    async def delete_weight(model_id: str, endpoint_id: str) -> bool:
        _sync_weight_rv()
        weight_writes[(model_id, endpoint_id)] = _DELETED
        return True

    op_store.list_weight_overrides_for_model = AsyncMock(
        return_value=[], side_effect=list_weights_for_model
    )
    op_store.upsert_weight_override = AsyncMock(side_effect=upsert_weight)
    op_store.delete_weight_override = AsyncMock(return_value=True, side_effect=delete_weight)
    _sync_weight_rv()

    # --- model_visibility_overrides -------------------------------------------
    visibility_writes: dict[str, dict | object] = {}
    vis_rv_id = [0]

    def _sync_vis_rv() -> None:
        v_id = id(op_store.get_model_visibility_override.return_value)
        if vis_rv_id[0] != v_id:
            if vis_rv_id[0] != 0:
                visibility_writes.clear()
            vis_rv_id[0] = v_id

    async def get_vis(model_id: str) -> dict | None:
        _sync_vis_rv()
        if model_id in visibility_writes:
            val = visibility_writes[model_id]
            return None if val is _DELETED else dict(val)  # type: ignore[arg-type]
        rv = op_store.get_model_visibility_override.return_value
        if isinstance(rv, dict):
            if "model_id" not in rv or rv["model_id"] == model_id:
                return dict(rv)
            return None
        return rv

    async def set_vis(model_id: str, required_role: str, updated_by: str | None):
        _sync_vis_rv()
        visibility_writes[model_id] = {
            "model_id": model_id,
            "required_role": required_role,
            "updated_by": updated_by,
        }

    async def delete_vis(model_id: str) -> bool:
        _sync_vis_rv()
        visibility_writes[model_id] = _DELETED
        return True

    op_store.get_model_visibility_override = AsyncMock(return_value=None, side_effect=get_vis)
    op_store.set_model_visibility_override = AsyncMock(side_effect=set_vis)
    op_store.delete_model_visibility_override = AsyncMock(return_value=True, side_effect=delete_vis)
    _sync_vis_rv()

    op_store.get_model_concurrency_exemption = AsyncMock(return_value=None)
    op_store.set_model_concurrency_exemption = AsyncMock()
    op_store.delete_model_concurrency_exemption = AsyncMock(return_value=True)

    # --- route_capability_overrides -------------------------------------------
    # Capability overrides behave like the table: the sync after an edit reads
    # back what the edit wrote, as JSON text the way asyncpg returns JSONB.
    capability_rows: dict[tuple[str, str], dict] = {}

    async def upsert_capability_override(model_id, route_id, capabilities, updated_by):
        capability_rows[(model_id, route_id)] = {
            "model_id": model_id,
            "route_id": route_id,
            "capabilities": json.dumps(capabilities),
            "updated_by": updated_by,
        }

    async def delete_capability_override(model_id, route_id):
        return capability_rows.pop((model_id, route_id), None) is not None

    async def list_capability_overrides_for_model(model_id):
        return [row for (owner, _), row in sorted(capability_rows.items()) if owner == model_id]

    async def list_all_capability_overrides():
        return [row for _, row in sorted(capability_rows.items())]

    op_store.capability_rows = capability_rows
    op_store.list_route_capability_overrides_for_model = AsyncMock(
        side_effect=list_capability_overrides_for_model
    )
    op_store.list_all_route_capability_overrides = AsyncMock(
        side_effect=list_all_capability_overrides
    )
    op_store.upsert_route_capability_override = AsyncMock(side_effect=upsert_capability_override)
    op_store.delete_route_capability_override = AsyncMock(side_effect=delete_capability_override)

    async def delete_runtime_model_state_impl(model_id: str, setting_keys=()) -> bool:
        _sync_candidate_rv()
        _sync_config_rv()
        _sync_setting_rv()
        _sync_state_rv()
        _sync_weight_rv()
        for row in await list_candidates_for_model(model_id):
            candidate_writes[(model_id, str(row["route_id"]))] = _DELETED
        for row in await list_configs_for_model(model_id):
            config_writes[(model_id, str(row["route_id"]))] = _DELETED
        for key in list(capability_rows):
            if key[0] == model_id:
                capability_rows.pop(key, None)
        for row in await list_all_route_states():
            if row["model_id"] == model_id:
                route_state_writes[(model_id, str(row["route_id"]))] = _DELETED
        for row in await list_weights_for_model(model_id):
            weight_writes[(model_id, str(row["endpoint_id"]))] = _DELETED
        for setting_key in setting_keys:
            setting_writes[str(setting_key)] = _DELETED
        return True

    op_store.delete_runtime_model_state = AsyncMock(
        return_value=True, side_effect=delete_runtime_model_state_impl
    )

    op_store.list_disabled_providers = AsyncMock(return_value=[])
    op_store.list_provider_definitions = AsyncMock(return_value=[])
    op_store.get_provider_key_full = AsyncMock(return_value=None)
    op_store.list_provider_keys = AsyncMock(return_value=[])

    async def list_provider_keys_full(provider, *, exclude_ids=None):
        # The row a test resolves by id is an active key of its provider, as
        # the table would list it; avoid leaking a route-bound key into shared
        # unbound pools when ``exclude_ids`` excludes it.
        listed = list(op_store.list_provider_keys_full.return_value)
        row = op_store.get_provider_key_full.return_value
        if isinstance(row, tuple) and row[0] == provider and row[1] not in listed:
            if not exclude_ids:
                listed.append(row[1])
            else:
                excluded = set(exclude_ids)
                key_rows = op_store.list_provider_keys.return_value or []
                active_ids = {
                    (r.get("id") if isinstance(r, dict) else getattr(r, "id", None))
                    for r in key_rows
                    if (
                        (r.get("provider") if isinstance(r, dict) else getattr(r, "provider", None))
                        == provider
                        and (
                            r.get("status", "active")
                            if isinstance(r, dict)
                            else getattr(r, "status", "active")
                        )
                        == "active"
                    )
                }
                if active_ids and not active_ids.issubset(excluded):
                    listed.append(row[1])
        return listed

    op_store.list_provider_keys_full = AsyncMock(
        return_value=[], side_effect=list_provider_keys_full
    )
    op_store.list_disabled_provider_env_key_hashes = AsyncMock(return_value=set())
    op_store.list_removed_provider_env_key_hashes = AsyncMock(return_value=set())
    # Tier reservations: none, read as the store reads them, so a route install
    # loads them rather than logging that it could not.
    op_store.list_provider_env_key_min_roles = AsyncMock(return_value={})
    op_store.list_provider_key_min_roles = AsyncMock(return_value={})
    op_store.list_provider_key_states = AsyncMock(
        side_effect=partial(ProviderKeyStates.list_provider_key_states, op_store)
    )
    # No custom provider's definition row unless a test gives one.
    op_store.get_provider_definition = AsyncMock(return_value=None)
    op_store.get_user_by_id = AsyncMock(return_value=None)
    op_store.create_audit_log = AsyncMock()
    return op_store


@pytest.fixture
async def admin_client(monkeypatch):
    dynamic_keys.reset()

    op_store = _build_stateful_op_store()

    route_executor = FixedRouter()
    chutes = _compat_adapter(
        provider="chutes",
        endpoint_id="minimax-fast:chutes-api",
        base_url="https://llm.chutes.ai/v1",
        provider_model_id="MiniMaxAI/MiniMax-M2.5-TEE",
        provider_type="quota",
        quota_pool="chutes-minimax-fast-daily",
        quota_source={
            "provider": "chutes",
            "usage_label": "Daily requests",
            "unit": "requests",
        },
        quota={"limit": 5000},
    )
    featherless = _compat_adapter(
        provider="featherless",
        endpoint_id="minimax-fast:featherless-api",
        base_url="https://api.featherless.ai/v1",
        provider_model_id="MiniMaxAI/MiniMax-M2.5",
        provider_type="concurrency",
        concurrency_pool="featherless-minimax-fast",
        concurrency={"limit": 1},
    )
    deepinfra = _openrouter_deepinfra_adapter()
    route_executor.register_route(
        "minimax-fast",
        [(chutes, 1.0), (featherless, 1.0), (deepinfra, 1.0)],
        aliases=["MiniMax-Fast"],
    )

    for provider, adapter in (
        ("chutes", chutes),
        ("featherless", featherless),
        ("openrouter", deepinfra),
    ):
        dynamic_keys.register_known_provider(provider)
        dynamic_keys.register_adapter_for_provider(provider, adapter)

    # Avoid live HTTP quota fetches from started RouteWiseRouter background tasks.
    monkeypatch.setattr(RouteWiseRouter, "_refresh_quota_snapshots_loop", AsyncMock())

    registry = ModelRouterRegistry(
        models_config={"minimax-fast": {"router": "routewise"}},
        default_router_name="routewise",
        alias_to_model={"MiniMax-Fast": "minimax-fast"},
        shared_fixed_router=route_executor,
    )
    initial_routewise = registry.get_router("minimax-fast")

    # The config store shares the operational store's database, as startup makes them.
    op_store.on_connection = MagicMock(return_value=op_store)
    app_config.attach(RoutingConfigStore(op_store, catalog_models=route_executor.routes))

    app = FastAPI()
    app.state.services = AppServices(
        router=route_executor,
        model_router_registry=registry,
        operational_store=op_store,
        db_pools=MagicMock(),
        log_store=MagicMock(),
    )
    route_executor._test_live_table = app.state.services.live_routing_table  # type: ignore[attr-defined]
    app.include_router(admin_router.router)

    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    monkeypatch.setattr(
        "serving.servers.routers.admin.provider_routes.log_admin_action",
        AsyncMock(),
    )
    verify_mock = AsyncMock()
    monkeypatch.setattr(
        "serving.servers.routers.admin.provider_routes._verify_provider_route",
        verify_mock,
    )

    async def fake_openrouter_endpoint_payload(_model_id: str):
        return OPENROUTER_ENDPOINT_PAYLOAD

    monkeypatch.setattr(
        provider_routes,
        "_fetch_openrouter_endpoint_payload",
        fake_openrouter_endpoint_payload,
    )
    monkeypatch.setattr(
        "serving.routing_runtime.specs.fetch_openrouter_endpoint_payload",
        fake_openrouter_endpoint_payload,
    )
    monkeypatch.setattr(
        provider_routes.socket,
        "getaddrinfo",
        lambda _host, port, **_kwargs: [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                ("93.184.216.34", port or 443),
            )
        ],
    )

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            client.app = app  # type: ignore[attr-defined]
            yield client, op_store, route_executor, initial_routewise, verify_mock
    finally:
        services = app.state.services
        services.live_routing_table.retire_idle_routers_for_shutdown(
            extra_routers=services.managed_routers,
        )
        await services.live_routing_table.await_drain_tasks()
        dynamic_keys.reset()
