"""``0040_explicit_deployment_type``: replace persisted ``'auto'`` with explicit classifications."""

from __future__ import annotations

import json

import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

REVISION = "0040_explicit_deployment_type"
PREVIOUS = "0039_experiments"


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def test_upgrade_backfills_auto_rows_marks_inferred_and_round_trips(scratch):
    await mig.upgrade(scratch, PREVIOUS)
    legacy_catalog = {
        "models": [
            {
                "id": "mixed-model",
                "route": [
                    {
                        "kind": "vllm",
                        "base_url": "http://localhost:8000/v1",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "openrouter",
                        "base_url": "https://openrouter.ai/api/v1",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "openai_compat",
                        "base_url": "http://10.0.0.5:8000/v1",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "openai_compat",
                        "base_url": "${EXAMPLE_UPSTREAM_BASE_URL}",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "zai",
                        "base_url": "https://api.z.ai/v4",
                        "deployment_type": "provider_api",
                    },
                ],
            }
        ]
    }
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO provider_route_configs "
            "(model_id, route_id, provider, base_url, provider_model_id, deployment_type) "
            "VALUES "
            "('m', 'r-local-auto', 'vllm', 'http://localhost:8000/v1', 'served', 'auto'), "
            "('m', 'r-lan-auto', 'openai_compat', 'http://10.0.0.5:8000/v1', 'served', 'auto'), "
            "('m', 'r-cloud-auto', 'openrouter', 'https://openrouter.ai/api/v1', 'served', 'auto'), "
            "('m', 'r-null', 'openrouter', 'https://openrouter.ai/api/v1', 'served', NULL), "
            "('m', 'r-explicit', 'openai_compat', 'http://10.0.0.5:8000/v1', 'served', 'provider_api')"
        )
        await conn.execute(
            "INSERT INTO provider_route_candidates "
            "(model_id, route_id, route_type, provider, base_url, provider_model_id, weight, deployment_type) "
            "VALUES "
            "('m', 'c-local-auto', 'on_demand', 'sglang', 'http://127.0.0.1:30000/v1', 'served', 1.0, 'auto'), "
            "('m', 'c-lan-auto', 'on_demand', 'openai_compat', 'http://10.0.0.5:8000/v1', 'served', 1.0, 'auto'), "
            "('m', 'c-vllm-remote', 'on_demand', 'vllm', 'http://203.0.113.9:8000/v1', 'served', 1.0, 'auto'), "
            "('m', 'c-explicit', 'on_demand', 'openai_compat', 'http://10.0.0.5:8000/v1', 'served', 1.0, 'provider_api')"
        )
        await conn.execute(
            "INSERT INTO app_config (key, value, secret, source) "
            "VALUES ('MODEL_CATALOG', $1, FALSE, 'admin') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            json.dumps(legacy_catalog),
        )

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        configs = {
            row["route_id"]: (row["deployment_type"], row["deployment_type_inferred"])
            for row in await conn.fetch(
                "SELECT route_id, deployment_type, deployment_type_inferred "
                "FROM provider_route_configs WHERE model_id = 'm'"
            )
        }
        candidates = {
            row["route_id"]: (row["deployment_type"], row["deployment_type_inferred"])
            for row in await conn.fetch(
                "SELECT route_id, deployment_type, deployment_type_inferred "
                "FROM provider_route_candidates WHERE model_id = 'm'"
            )
        }
        # New inserts omitting deployment_type receive the updated default 'provider_api'.
        await conn.execute(
            "INSERT INTO provider_route_candidates "
            "(model_id, route_id, route_type, provider, base_url, provider_model_id, weight) "
            "VALUES ('m', 'c-default-after', 'on_demand', 'openrouter', "
            "'https://openrouter.ai/api/v1', 'served', 1.0)"
        )
        inserted_default = await conn.fetchrow(
            "SELECT deployment_type, deployment_type_inferred "
            "FROM provider_route_candidates WHERE model_id = 'm' AND route_id = 'c-default-after'"
        )
        catalog_raw = await conn.fetchval(
            "SELECT value FROM app_config WHERE key = 'MODEL_CATALOG'"
        )

    assert configs == {
        "r-local-auto": ("self_hosted", True),
        "r-lan-auto": ("provider_api", True),
        "r-cloud-auto": ("provider_api", True),
        "r-null": (None, False),
        "r-explicit": ("provider_api", False),
    }
    assert candidates == {
        "c-local-auto": ("self_hosted", True),
        "c-lan-auto": ("provider_api", True),
        "c-vllm-remote": ("provider_api", True),
        "c-explicit": ("provider_api", False),
    }
    assert (inserted_default["deployment_type"], inserted_default["deployment_type_inferred"]) == (
        "provider_api",
        False,
    )
    catalog_routes = json.loads(catalog_raw)["models"][0]["route"]
    assert catalog_routes[0]["deployment_type"] == "self_hosted"
    assert catalog_routes[1]["deployment_type"] == "provider_api"
    assert "deployment_type" not in catalog_routes[2]
    assert "deployment_type" not in catalog_routes[3]
    assert catalog_routes[4]["deployment_type"] == "provider_api"

    # Downgrade restores the column default to 'auto' and preserves explicit rows;
    # re-upgrading is idempotent.
    await mig.downgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO provider_route_candidates "
            "(model_id, route_id, route_type, provider, base_url, provider_model_id, weight) "
            "VALUES ('m', 'c-default-downgraded', 'on_demand', 'openrouter', "
            "'https://openrouter.ai/api/v1', 'served', 1.0)"
        )
        downgraded_default = await conn.fetchval(
            "SELECT deployment_type FROM provider_route_candidates "
            "WHERE model_id = 'm' AND route_id = 'c-default-downgraded'"
        )
    assert downgraded_default == "auto"

    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        reupgraded = await conn.fetchrow(
            "SELECT deployment_type, deployment_type_inferred "
            "FROM provider_route_candidates WHERE model_id = 'm' AND route_id = 'c-default-downgraded'"
        )
    assert (reupgraded["deployment_type"], reupgraded["deployment_type_inferred"]) == (
        "provider_api",
        True,
    )
