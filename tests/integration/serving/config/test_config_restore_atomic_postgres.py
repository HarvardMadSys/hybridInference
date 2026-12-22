"""A configuration restore commits every table or none of them (PostgreSQL).

The operational and batch tables used to be written on connections of their
own, from inside the ``app_config`` transaction: a failure part-way rolled
``app_config`` back and left provider keys, settings and routes replaced. They
are now written on the transaction's own connection.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException, Request, Response

from serving.config import app_config, nimbus_instances, nimbus_routes
from serving.config.app_config_store import AppConfigStore, ConfigRow
from serving.nimbus_manager.contract import lease_path
from serving.schemas_config import ConfigBackupPayload, ConfigRestoreRequest
from serving.servers.routers.admin import config_backup
from serving.storage.batch_store import BatchStore
from serving.storage.cache import CachedOperationalStore
from serving.storage.cache_backend import InMemoryCache
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON, nimbus_backup_setting

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]

OLD_KEY = "sk-itest-restore-old-0123456789abcdef"


@pytest_asyncio.fixture
async def stores(monkeypatch, tmp_path):
    from serving.config.app_config_registry import static_entries
    from serving.config.settings import get_settings

    for entry in static_entries():
        monkeypatch.delenv(entry.key, raising=False)
    get_settings.cache_clear()

    pool = await postgres.create_pool(min_size=1, max_size=4)

    async def wipe() -> None:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM app_config WHERE key IN ('SITE_NAME', 'MODEL_CATALOG')")
            await conn.execute("DELETE FROM provider_api_keys WHERE provider = 'itest-restore'")
            await conn.execute(
                "DELETE FROM site_settings WHERE key IN ('auto_mode_enabled', 'signup_enabled', "
                "'model_required_role:itest-model', 'model_router_strategy:itest-model', $1, $2)",
                nimbus_routes.SETTING_KEY,
                nimbus_instances.SETTING_KEY,
            )
            await conn.execute(
                "DELETE FROM provider_route_candidates WHERE model_id = 'itest-model'"
            )
            await conn.execute("DELETE FROM signup_allowed_domains WHERE domain LIKE 'itest-%'")
            await conn.execute("DELETE FROM batch_model_limits WHERE model_id = 'itest-model'")
            await conn.execute("DELETE FROM provider_route_configs WHERE model_id = 'itest-model'")
            await conn.execute("DELETE FROM provider_route_states WHERE model_id = 'itest-model'")
            await conn.execute(
                "DELETE FROM routing_config_revisions WHERE model_id = 'itest-model'"
            )

    await wipe()
    config_store = AppConfigStore(pool)
    await config_store.write([ConfigRow("SITE_NAME", "Before Restore")])
    await app_config.load(config_store, bootstrap=False)
    app_config.attach(config_store)
    op_store = CachedOperationalStore(PostgresOperationalStore(pool), InMemoryCache())
    batch_store = BatchStore(pool)
    await op_store.add_provider_key(
        provider="itest-restore",
        api_key=OLD_KEY,
        label="before",
        created_by=None,
        key_id="itest-restore-key",
    )
    await op_store.set_setting("auto_mode_enabled", "false", "bool", "itest")
    try:
        yield pool, op_store, batch_store
    finally:
        await wipe()
        await pool.close()


def _payload(**overrides) -> ConfigBackupPayload:
    data = {
        "schema_version": 1,
        "app_config": [{"key": "SITE_NAME", "value": "After Restore", "source": "admin"}],
        "site_settings": [{"key": "auto_mode_enabled", "value": "true", "value_type": "bool"}],
        "provider_keys": [
            {
                "id": "itest-restore-key",
                "provider": "itest-restore",
                "api_key": "sk-itest-restore-new-0123456789abcdef",
                "label": "after",
            }
        ],
        "batch_model_limits": {"itest-model": 2},
        "signup_allowed_domains": [{"domain": "itest-restore.example", "is_wildcard": False}],
    }
    data.update(overrides)
    return ConfigBackupPayload(**data)


async def _restore(op_store, batch_store, payload, *, admin_user_id) -> app_config.RestoreSummary:
    async def apply_in_transaction(transaction) -> None:
        async with config_backup._stores_in(transaction, op_store, batch_store) as (
            tx_op,
            tx_batch,
        ):
            await config_backup._apply_operational_and_batch_stores(
                tx_op, tx_batch, payload, "itest-admin", admin_user_id
            )

    return await app_config.restore_rows(
        [row.model_dump() for row in payload.app_config],
        updated_by="itest-admin",
        before_commit=apply_in_transaction,
    )


async def _state(pool) -> dict:
    async with pool.acquire() as conn:
        return {
            "site_name": await conn.fetchval(
                "SELECT value FROM app_config WHERE key = 'SITE_NAME'"
            ),
            "key": await conn.fetchval(
                "SELECT api_key FROM provider_api_keys WHERE id = 'itest-restore-key'"
            ),
            "setting": await conn.fetchval(
                "SELECT value FROM site_settings WHERE key = 'auto_mode_enabled'"
            ),
            "limit": await conn.fetchval(
                "SELECT max_concurrency FROM batch_model_limits WHERE model_id = 'itest-model'"
            ),
            "domains": await conn.fetchval(
                "SELECT count(*) FROM signup_allowed_domains WHERE domain LIKE 'itest-%'"
            ),
        }


async def test_a_failure_in_the_last_table_leaves_every_table_as_it_was(stores) -> None:
    pool, op_store, batch_store = stores
    before = await _state(pool)
    assert before["key"] == OLD_KEY

    # The allowlist is written last; a creator that is no account breaks its
    # foreign key after every other table has been written.
    with pytest.raises(Exception, match="foreign key"):
        await _restore(op_store, batch_store, _payload(), admin_user_id="no-such-account")

    assert await _state(pool) == before


async def test_a_restore_that_succeeds_commits_every_table(stores) -> None:
    pool, op_store, batch_store = stores

    await _restore(op_store, batch_store, _payload(), admin_user_id=None)

    assert await _state(pool) == {
        "site_name": "After Restore",
        "key": "sk-itest-restore-new-0123456789abcdef",
        "setting": "True",
        "limit": 2,
        "domains": 1,
    }


async def test_a_withheld_provider_key_keeps_its_value(stores) -> None:
    pool, op_store, batch_store = stores
    payload = _payload(
        provider_keys=[
            {
                "id": "itest-restore-key",
                "provider": "itest-restore",
                "api_key": None,
                "label": "relabelled",
            }
        ]
    )

    await _restore(op_store, batch_store, payload, admin_user_id=None)

    state = await _state(pool)
    assert state["key"] == OLD_KEY
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT label FROM provider_api_keys WHERE id = 'itest-restore-key'"
            )
            == "relabelled"
        )


async def test_a_restore_refuses_a_security_change_made_after_its_plan(stores) -> None:
    """Another administrator's change after the confirmation is not reverted unconfirmed."""
    pool, op_store, batch_store = stores
    payload = _payload(
        site_settings=[
            {"key": "auto_mode_enabled", "value": "true", "value_type": "bool"},
            {"key": "signup_enabled", "value": "false", "value_type": "bool"},
        ]
    )
    await op_store.set_setting("signup_enabled", "false", "bool", "itest")
    confirmed, _not_restored, _summary = await config_backup._restore_plan(payload, op_store)
    assert "site_settings:signup_enabled" not in confirmed
    # Sign-up opened elsewhere while the administrator typed the password.
    await op_store.set_setting("signup_enabled", "true", "bool", "itest-other-admin")
    before = await _state(pool)

    async def check_plan(transaction, summary) -> None:
        await config_backup._check_confirmed_plan(
            transaction,
            summary,
            payload=payload,
            op_store=op_store,
            batch_store=batch_store,
            confirmed=confirmed,
            services=None,
            checked_routes=None,
        )

    async def apply_in_transaction(transaction) -> None:
        async with config_backup._stores_in(transaction, op_store, batch_store) as (tx, tb):
            await config_backup._apply_operational_and_batch_stores(
                tx, tb, payload, "itest-admin", None
            )

    with pytest.raises(app_config.ConfigUpdateError) as refused:
        await app_config.restore_rows(
            [row.model_dump() for row in payload.app_config],
            updated_by="itest-admin",
            check_plan=check_plan,
            before_commit=apply_in_transaction,
        )

    assert refused.value.status_code == 409
    assert "site_settings:signup_enabled" in refused.value.detail
    assert await _state(pool) == before
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval("SELECT value FROM site_settings WHERE key = 'signup_enabled'")
            == "true"
        )


async def test_a_restore_refuses_a_route_deleted_after_its_plan(stores, monkeypatch) -> None:
    """What a restore would move is worked out again on its transaction's connection.

    With private networks off, the plan checked no route: the bundle keeps the
    stored edit, on a private address. Deleted elsewhere since, the route would
    come back on that edit unchecked.
    """
    pool, op_store, batch_store = stores
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")
    edit = {
        "model_id": "itest-model",
        "route_id": "itest-model:api",
        "provider": "itest-restore",
        "base_url": "http://10.0.0.7:8000/v1",
        "provider_model_id": "itest-chat",
        "deployment_type": "self_hosted",
    }
    await op_store.upsert_provider_route_config(
        edit["model_id"],
        edit["route_id"],
        edit["provider"],
        None,
        edit["base_url"],
        None,
        edit["provider_model_id"],
        None,
        None,
        "itest",
        deployment_type=edit["deployment_type"],
    )
    payload = _payload(provider_route_configs=[edit])
    checked = await config_backup._refuse_private_route_targets(payload, op_store, None)
    assert checked == frozenset()
    confirmed, _not_restored, _summary = await config_backup._restore_plan(payload, op_store)
    # Deleted elsewhere while the administrator typed the password.
    await op_store.set_provider_route_state(
        edit["model_id"], edit["route_id"], disabled=False, removed=True, updated_by="itest-other"
    )
    before = await _state(pool)

    async def check_plan(transaction, summary) -> None:
        await config_backup._check_confirmed_plan(
            transaction,
            summary,
            payload=payload,
            op_store=op_store,
            batch_store=batch_store,
            confirmed=confirmed,
            services=None,
            checked_routes=checked,
        )

    async def apply_in_transaction(transaction) -> None:
        async with config_backup._stores_in(transaction, op_store, batch_store) as (tx, tb):
            await config_backup._apply_operational_and_batch_stores(
                tx, tb, payload, "itest-admin", None
            )

    with pytest.raises(app_config.ConfigUpdateError) as refused:
        await app_config.restore_rows(
            [row.model_dump() for row in payload.app_config],
            updated_by="itest-admin",
            check_plan=check_plan,
            before_commit=apply_in_transaction,
        )

    assert refused.value.status_code == 409
    assert "provider_route_configs:itest-model/itest-model:api" in refused.value.detail
    assert await _state(pool) == before
    [state] = [
        row
        for row in await op_store.list_all_provider_route_states()
        if row["model_id"] == edit["model_id"]
    ]
    assert state["removed"] is True


@pytest.fixture
def restore_bundle(stores, monkeypatch):
    _, op_store, batch_store = stores
    services = SimpleNamespace(batch_store=batch_store)
    monkeypatch.setattr(config_backup, "_confirm_administrator", AsyncMock())
    monkeypatch.setattr(config_backup, "log_admin_action", AsyncMock())
    monkeypatch.setattr(config_backup, "_refresh_live_caches", AsyncMock())
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")

    async def restore(bundle):
        changes, *_ = await config_backup._plan_or_refuse(bundle, op_store, services)
        await config_backup.restore_config_backup(
            Request({"type": "http"}),
            Response(),
            ConfigRestoreRequest(**bundle.model_dump(), confirm_security_changes=changes),
            admin_id="itest",
            services=services,
            op_store=op_store,
        )

    return restore


async def test_nimbus_restore_cannot_create_an_unbound_process(stores, restore_bundle):
    pool, op_store, _ = stores
    spec = {"engine_url": "http://127.0.0.1:30000", "base_profile_json": NIMBUS_PROFILE_JSON}
    document = {"epoch": "1", "revision": 1, "instances": {"gpu": spec | {"enabled": True}}}
    row = {"key": nimbus_instances.SETTING_KEY, "value": json.dumps(document)}
    before = await _state(pool)
    with pytest.raises(HTTPException) as exc:
        await restore_bundle(_payload(site_settings=[row]))
    assert exc.value.status_code == 422
    assert "unbound" in exc.value.detail
    assert await _state(pool) == before
    assert await op_store.get_setting(nimbus_instances.SETTING_KEY) is None


async def test_catalog_only_restore_cannot_reassign_a_managed_process(stores, restore_bundle):
    pool, op_store, _ = stores
    spec = {"engine_url": "http://127.0.0.1:30000", "base_profile_json": NIMBUS_PROFILE_JSON}
    document = {"epoch": "1", "revision": 1, "instances": {"gpu": spec | {"enabled": True}}}
    route = {
        "kind": "sglang",
        "deployment_type": "self_hosted",
        "base_url": spec["engine_url"] + "/v1",
        "admission": "nimbus",
        "admission_lease_socket": lease_path("gpu"),
    }

    def bundle(model_id, raw):
        catalog = json.dumps({"models": [{"id": model_id, "route": [route]}]})
        return _payload(
            app_config=[{"key": "MODEL_CATALOG", "value": catalog, "source": "admin"}],
            site_settings=[{"key": nimbus_instances.SETTING_KEY, "value": raw}],
        )

    await restore_bundle(bundle("one", json.dumps(document)))
    current = (await op_store.get_setting(nimbus_instances.SETTING_KEY))["value"]
    with pytest.raises(HTTPException) as exc:
        await restore_bundle(bundle("two", current))
    assert exc.value.status_code == 409
    assert "reassign" in exc.value.detail
    saved = await pool.fetchval("SELECT value FROM app_config WHERE key = 'MODEL_CATALOG'")
    assert json.loads(saved)["models"][0]["id"] == "one"


async def test_nimbus_restore_rejects_lease_bypass_and_publishes_committed_revisions(
    stores, restore_bundle
) -> None:
    pool, op_store, _ = stores

    async def revision():
        return await pool.fetchval(
            "SELECT revision FROM routing_config_revisions WHERE model_id = 'itest-model'"
        )

    settings = [
        {"key": "model_required_role:itest-model", "value": "free"},
        {"key": "model_router_strategy:itest-model", "value": "fixed"},
    ]
    cloud = {
        "model_id": "itest-model",
        "route_id": "route-cloud",
        "route_type": "on_demand",
        "provider": "openai_compat",
        "provider_model_id": "org/model",
        "base_url": "https://1.1.1.1/v1",
        "deployment_type": "provider_api",
        "pricing": {"prompt": "0", "completion": "0"},
    }
    # A legacy worker sees only this candidate. Reject the entire restore if
    # the candidate would reach the leased engine, even via a different path.
    target = [*settings, nimbus_backup_setting("itest-model")]
    bypass = cloud | {"base_url": "http://127.0.0.1:30000/other"}
    before = await _state(pool)
    with pytest.raises(HTTPException) as exc:
        await restore_bundle(_payload(site_settings=target, provider_route_candidates=[bypass]))
    assert exc.value.status_code in {409, 422}
    assert await _state(pool) == before
    assert await revision() is None
    assert await op_store.get_setting(nimbus_routes.SETTING_KEY) is None

    await restore_bundle(_payload(site_settings=target, provider_route_candidates=[cloud]))
    first = await revision()
    assert first > 0
    assert (await nimbus_routes.load(op_store))["itest-model"]["active"]
    epoch = (await nimbus_instances.load_document(op_store))["epoch"]
    assert int(epoch) > 0
    assert (
        await pool.fetchval(
            "SELECT base_url FROM provider_route_candidates WHERE model_id = 'itest-model'"
        )
        == cloud["base_url"]
    )

    # Adding a catalog entry with the same ID would silently move this
    # runtime binding to the catalog model after the next worker restart.
    catalog = json.dumps(
        {
            "models": [
                {"id": "itest-model", "provider": "openai_compat", "base_url": cloud["base_url"]}
            ]
        }
    )
    with pytest.raises(HTTPException) as exc:
        await restore_bundle(
            _payload(
                app_config=[{"key": "MODEL_CATALOG", "value": catalog, "source": "admin"}],
                site_settings=target,
                provider_route_candidates=[cloud],
            )
        )
    assert exc.value.status_code == 409
    assert await revision() == first

    # Restoring a pre-Nimbus backup must also invalidate a previously local model.
    await restore_bundle(_payload(site_settings=settings, provider_route_candidates=[cloud]))
    assert await revision() > first
    assert await nimbus_routes.load(op_store) == {}
    assert int((await nimbus_instances.load_document(op_store))["epoch"]) > int(epoch)
