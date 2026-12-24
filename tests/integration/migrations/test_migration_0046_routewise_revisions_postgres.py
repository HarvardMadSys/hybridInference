"""Verify 0046 routing revision triggers, nimbus_model_routes scoping, and mixed-worker safety."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from serving.config import nimbus_routes
from serving.schemas_admin import CreateProviderRouteModelRequest
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import migrations as mig, postgres
from tests.fixtures.nimbus import nimbus_backup_setting

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]


def _nimbus_doc(
    model_id: str,
    *,
    cap: int = 1024,
    api_key_id: str | None = None,
    port: int = 30000,
    route_suffix: str = "0000000000000001",
) -> dict:
    raw = json.loads(nimbus_backup_setting(model_id)["value"])
    entry = raw[model_id]
    entry["cloud_max_input_tokens"] = cap
    entry["engines"][0]["route_id"] = f"nimbus-{route_suffix}"
    entry["engines"][0]["base_url"] = f"http://127.0.0.1:{port}/v1"
    entry["engines"][0]["admission_lease_socket"] = f"/tmp/nimbus-{route_suffix}.sock"
    entry["engines"][0]["api_key_id"] = api_key_id
    return raw


async def test_0046_triggers_scope_single_model_vs_shared_provider_changes():
    """Verify RouteWise, visibility, route key-pin, and nimbus_model_routes revision scopes."""
    async with mig.scratch_database() as database:
        version = "0046_routewise_revisions"
        await mig.upgrade(database, version)
        await mig.downgrade(database, "0045_drop_unused_indexes")
        await mig.upgrade(database, version)
        async with mig.connected(database) as conn:
            source = "SELECT revision FROM config_source_revisions WHERE source = 'routing'"
            scope = "SELECT revision FROM routing_config_revisions WHERE model_id = $1"
            revision = await conn.fetchval(source) or 0

            for key, statement in (
                (
                    "@routewise_defaults",
                    "INSERT INTO site_settings(key, value, value_type) "
                    "VALUES ('routewise_budget_alpha', '0.5', 'float')",
                ),
                (
                    "@routewise_defaults",
                    "UPDATE site_settings SET value = '0.8' WHERE key = 'routewise_budget_alpha'",
                ),
                (
                    "@routewise_defaults",
                    "INSERT INTO site_settings(key, value, value_type) "
                    "VALUES ('routewise_probe_enabled', 'true', 'bool')",
                ),
                (
                    "@routewise_defaults",
                    "DELETE FROM site_settings WHERE key = 'routewise_probe_enabled'",
                ),
                (
                    "org:model-a:free",
                    "INSERT INTO site_settings(key, value, value_type) "
                    "VALUES ('model_routewise_setting:routewise_latency_slo_sec:org:model-a:free', "
                    "'1.25', 'float')",
                ),
                (
                    "org:model-a:free",
                    "UPDATE site_settings SET value = '2.0' "
                    "WHERE key = 'model_routewise_setting:routewise_latency_slo_sec:org:model-a:free'",
                ),
                (
                    "org:model-a:free",
                    "DELETE FROM site_settings "
                    "WHERE key = 'model_routewise_setting:routewise_latency_slo_sec:org:model-a:free'",
                ),
                (
                    "one",
                    "INSERT INTO provider_weight_overrides(model_id, endpoint_id, weight) "
                    "VALUES ('one', 'ep-a', 1.0)",
                ),
                (
                    "one",
                    "INSERT INTO model_visibility_overrides(model_id, required_role) "
                    "VALUES ('one', 'admin')",
                ),
                (
                    "one",
                    "DELETE FROM model_visibility_overrides WHERE model_id = 'one'",
                ),
            ):
                await conn.execute(statement)
                revision += 1
                assert await conn.fetchval(source) == revision, statement
                assert await conn.fetchval(scope, key) == revision, statement

            # Retired/unrelated site_settings (and wrong 'nimbus_routes' key) must not advance revisions.
            for ignored_sql in (
                "INSERT INTO site_settings(key, value, value_type) "
                "VALUES ('routewise_latency_min_samples', '5', 'int')",
                "INSERT INTO site_settings(key, value, value_type) "
                "VALUES ('model_routewise_setting:routewise_latency_min_samples:one', '5', 'int')",
                "INSERT INTO site_settings(key, value, value_type) "
                "VALUES ('auto_mode_enabled', 'true', 'bool')",
                "INSERT INTO site_settings(key, value, value_type) "
                "VALUES ('nimbus_routes', '{}', 'json')",
            ):
                await conn.execute(ignored_sql)
                assert await conn.fetchval(source) == revision, ignored_sql

            # Candidate/config weight/env edits advance ONLY model scope; DB api_key_id changes also bump @providers.
            prov_rev = await conn.fetchval(scope, "@providers") or 0
            await conn.execute(
                "INSERT INTO provider_route_candidates("
                "model_id, route_id, route_type, provider, base_url, api_key_id, provider_model_id, weight"
                ") VALUES ('m-unbound', 'm-unbound:r1', 'on_demand', 'chutes', 'https://llm.chutes.ai/v1', NULL, 'qwen', 1.0)"
            )
            revision += 1
            assert await conn.fetchval(scope, "m-unbound") == revision
            assert (await conn.fetchval(scope, "@providers") or 0) == prov_rev

            await conn.execute(
                "UPDATE provider_route_candidates SET api_key_id = 'env:0123456789abcdef0123456789abcdef' "
                "WHERE model_id = 'm-unbound' AND route_id = 'm-unbound:r1'"
            )
            revision += 1
            assert await conn.fetchval(scope, "m-unbound") == revision
            assert (await conn.fetchval(scope, "@providers") or 0) == prov_rev

            await conn.execute(
                "INSERT INTO provider_route_candidates("
                "model_id, route_id, route_type, provider, base_url, api_key_id, provider_model_id, weight"
                ") VALUES ('m-pinned', 'm-pinned:r1', 'on_demand', 'chutes', 'https://llm.chutes.ai/v1', 'db-key-uuid-1', 'qwen', 1.0)"
            )
            revision += 1
            prov_rev = revision
            assert await conn.fetchval(scope, "m-pinned") == revision
            assert await conn.fetchval(scope, "@providers") == revision

            # Updating weight while keeping the same DB api_key_id bumps ONLY m-pinned, NOT @providers.
            await conn.execute(
                "UPDATE provider_route_candidates SET weight = 2.0 "
                "WHERE model_id = 'm-pinned' AND route_id = 'm-pinned:r1'"
            )
            revision += 1
            assert await conn.fetchval(scope, "m-pinned") == revision
            assert await conn.fetchval(scope, "@providers") == prov_rev

            # Unpinning the DB api_key_id bumps BOTH m-pinned and @providers.
            await conn.execute(
                "UPDATE provider_route_candidates SET api_key_id = NULL "
                "WHERE model_id = 'm-pinned' AND route_id = 'm-pinned:r1'"
            )
            revision += 1
            prov_rev = revision
            assert await conn.fetchval(scope, "m-pinned") == revision
            assert await conn.fetchval(scope, "@providers") == revision

            # Same behavior on provider_route_configs.
            await conn.execute(
                "INSERT INTO provider_route_configs("
                "model_id, route_id, provider, base_url, api_key_id, provider_model_id"
                ") VALUES ('cat-m', 'cat-m:r1', 'chutes', 'https://llm.chutes.ai/v1', 'db-key-uuid-2', 'qwen')"
            )
            revision += 1
            prov_rev = revision
            assert await conn.fetchval(scope, "cat-m") == revision
            assert await conn.fetchval(scope, "@providers") == revision

            await conn.execute(
                "DELETE FROM provider_route_configs WHERE model_id = 'cat-m' AND route_id = 'cat-m:r1'"
            )
            revision += 1
            prov_rev = revision
            assert await conn.fetchval(scope, "cat-m") == revision
            assert await conn.fetchval(scope, "@providers") == revision

            # Real setting key nimbus_model_routes:
            # 1) Adding m-n1 + m-n2 without DB key pins bumps ONLY m-n1 and m-n2, NOT @providers.
            doc_v1 = {
                **_nimbus_doc(
                    "m-n1", cap=2048, api_key_id=None, port=30001, route_suffix="0000000000000001"
                ),
                **_nimbus_doc(
                    "m-n2", cap=4096, api_key_id=None, port=30002, route_suffix="0000000000000002"
                ),
            }
            await conn.execute(
                "INSERT INTO site_settings(key, value, value_type) VALUES ($1, $2, 'json')",
                nimbus_routes.SETTING_KEY,
                json.dumps(doc_v1),
            )
            revision += 1
            m_n2_rev = revision
            assert await conn.fetchval(scope, "m-n1") == revision
            assert await conn.fetchval(scope, "m-n2") == revision
            assert await conn.fetchval(scope, "@providers") == prov_rev

            # 2) Single-model Nimbus parameter edit on m-n1 bumps ONLY m-n1 (neither m-n2 nor @providers).
            doc_v2 = {
                **_nimbus_doc(
                    "m-n1", cap=512, api_key_id=None, port=30001, route_suffix="0000000000000001"
                ),
                **_nimbus_doc(
                    "m-n2", cap=4096, api_key_id=None, port=30002, route_suffix="0000000000000002"
                ),
            }
            await conn.execute(
                "UPDATE site_settings SET value = $2 WHERE key = $1",
                nimbus_routes.SETTING_KEY,
                json.dumps(doc_v2),
            )
            revision += 1
            assert await conn.fetchval(scope, "m-n1") == revision
            assert await conn.fetchval(scope, "m-n2") == m_n2_rev
            assert await conn.fetchval(scope, "@providers") == prov_rev

            # 3) Pinning an env: key on m-n1 still bumps ONLY m-n1, NOT @providers.
            doc_v3 = {
                **_nimbus_doc(
                    "m-n1",
                    cap=512,
                    api_key_id="env:0123456789abcdef0123456789abcdef",
                    port=30001,
                    route_suffix="0000000000000001",
                ),
                **_nimbus_doc(
                    "m-n2", cap=4096, api_key_id=None, port=30002, route_suffix="0000000000000002"
                ),
            }
            await conn.execute(
                "UPDATE site_settings SET value = $2 WHERE key = $1",
                nimbus_routes.SETTING_KEY,
                json.dumps(doc_v3),
            )
            revision += 1
            assert await conn.fetchval(scope, "m-n1") == revision
            assert await conn.fetchval(scope, "m-n2") == m_n2_rev
            assert await conn.fetchval(scope, "@providers") == prov_rev

            # 4) Pinning a DB key on m-n1 bumps BOTH m-n1 and @providers (and NOT m-n2).
            doc_v4 = {
                **_nimbus_doc(
                    "m-n1",
                    cap=512,
                    api_key_id="db-key-nimbus-1",
                    port=30001,
                    route_suffix="0000000000000001",
                ),
                **_nimbus_doc(
                    "m-n2", cap=4096, api_key_id=None, port=30002, route_suffix="0000000000000002"
                ),
            }
            await conn.execute(
                "UPDATE site_settings SET value = $2 WHERE key = $1",
                nimbus_routes.SETTING_KEY,
                json.dumps(doc_v4),
            )
            revision += 1
            prov_rev = revision
            assert await conn.fetchval(scope, "m-n1") == revision
            assert await conn.fetchval(scope, "m-n2") == m_n2_rev
            assert await conn.fetchval(scope, "@providers") == revision

            # 5) Editing m-n1's cap while keeping the same DB key pin bumps ONLY m-n1, NOT @providers.
            doc_v5 = {
                **_nimbus_doc(
                    "m-n1",
                    cap=256,
                    api_key_id="db-key-nimbus-1",
                    port=30001,
                    route_suffix="0000000000000001",
                ),
                **_nimbus_doc(
                    "m-n2", cap=4096, api_key_id=None, port=30002, route_suffix="0000000000000002"
                ),
            }
            await conn.execute(
                "UPDATE site_settings SET value = $2 WHERE key = $1",
                nimbus_routes.SETTING_KEY,
                json.dumps(doc_v5),
            )
            revision += 1
            assert await conn.fetchval(scope, "m-n1") == revision
            assert await conn.fetchval(scope, "m-n2") == m_n2_rev
            assert await conn.fetchval(scope, "@providers") == prov_rev


async def test_0046_mixed_version_pre_0046_worker_runs_cleanly_against_new_schema(tmp_path):
    """Run an unmodified pre-0046 worker subprocess against the 0046 PostgreSQL schema."""
    for reserved_id in ("@providers", "@routewise_defaults"):
        with pytest.raises(ValidationError, match="reserved"):
            CreateProviderRouteModelRequest(
                model_id=reserved_id,
                route_type="on_demand",
                provider="chutes",
                base_url="https://llm.chutes.ai/v1",
                provider_model_id="qwen",
                pricing={"prompt": "0.1", "completion": "0.2"},
            )

    # Legacy stored nimbus_model_routes documents containing '@routewise_defaults' still decode.
    legacy_doc = _nimbus_doc("@routewise_defaults", cap=1024, port=30010)
    assert "@routewise_defaults" in nimbus_routes.decode(json.dumps(legacy_doc))

    pinned_pre_0046_sha = "90f69736a"
    repo_root = Path(__file__).resolve().parents[3]
    if shutil.which("git") is None:
        pytest.skip("git unavailable for pre-0046 mixed-worker check")
    cat_proc = subprocess.run(
        ["git", "cat-file", "-e", f"{pinned_pre_0046_sha}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if cat_proc.returncode != 0:
        pytest.skip(f"Pinned pre-0046 commit {pinned_pre_0046_sha} absent in shallow clone")

    async with mig.scratch_database() as database:
        await mig.upgrade(database, "0046_routewise_revisions")
        pool = await postgres.create_pool(database=database, min_size=1, max_size=3)
        try:
            op_store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
            await op_store.upsert_provider_definition(
                provider="gpu-compat",
                display_name="GPU Compat",
                adapter_kind="openai_compat",
                default_base_url="http://127.0.0.1:9501/v1",
                created_by=None,
                serves_without_key=True,
            )
            await op_store.set_setting("routewise_budget_alpha", "0.35", "float", None)
            await op_store.set_setting("model_required_role:m-compat", "free", "str", None)
            await op_store.set_setting("model_router_strategy:m-compat", "fixed", "str", None)
            await op_store.upsert_provider_route_candidate(
                "m-compat",
                "m-compat:local-9501",
                "on_demand",
                "gpu-compat",
                None,
                "http://127.0.0.1:9501/v1",
                None,
                "m-compat",
                None,
                None,
                1.0,
                {"prompt": "0.1", "completion": "0.2"},
                None,
                None,
            )

            prev_tree = tmp_path / "pre_0046_src"
            prev_tree.mkdir(parents=True, exist_ok=True)
            archive = subprocess.Popen(
                ["git", "archive", pinned_pre_0046_sha, "apps/backend"],
                cwd=repo_root,
                stdout=subprocess.PIPE,
            )
            subprocess.run(["tar", "-x", "-C", str(prev_tree)], stdin=archive.stdout, check=True)
            if archive.stdout is not None:
                archive.stdout.close()
            assert archive.wait() == 0

            db_target = postgres.target()
            prev_script = f"""
import asyncio, json, asyncpg
from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.config import live
from serving.config.routing_sync import RoutingSynchronizer
from serving.servers.deps import AppServices
from serving.servers.routers.admin.provider_routes import reconcile_model_from_store
from serving.storage.postgres_operational import PostgresOperationalStore

live.COORDINATOR.reporter = None

async def main():
    pool = await asyncpg.create_pool(
        host={db_target.host!r}, port={db_target.port!r}, user={db_target.user!r},
        password={db_target.password!r}, database={database!r}, min_size=1, max_size=2,
    )
    try:
        store = PostgresOperationalStore(pool, fence_secret={postgres.FENCE_SECRET!r})
        router = FixedRouter()
        services = AppServices(
            router=router,
            operational_store=store,
            model_router_registry=ModelRouterRegistry(models_config={{}}, shared_fixed_router=router),
        )
        sync = RoutingSynchronizer(services, pool, reconcile_model=reconcile_model_from_store)
        assert await sync.refresh() is True, sync.failed
        assert sync.state == "applied"
        assert "m-compat" in router.routes
        assert "@routewise_defaults" not in router.routes
        await store.set_setting("routewise_budget_alpha", "0.25", "float", None)
        assert await sync.refresh() is True, sync.failed
        assert sync.state == "applied"
    finally:
        await pool.close()

asyncio.run(main())
"""
            sub_env = dict(os.environ)
            sub_env["PYTHONPATH"] = str(prev_tree / "apps" / "backend")
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                prev_script,
                env=sub_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await proc.communicate()
            assert proc.returncode == 0, (
                f"Pre-0046 worker failed against 0046 schema:\n"
                f"stdout={out_b.decode()}\nstderr={err_b.decode()}"
            )
        finally:
            await pool.close()
