"""Bootstrap loads the database-backed configuration before anything reads it."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.config import app_config
from serving.config.settings import get_settings
from serving.observability.alert_history import (
    hooks as alert_history_hooks,
    runtime as alert_history_runtime,
)
from serving.servers import bootstrap
from tests.fixtures import postgres
from tests.fixtures.app_config_store import FakeAppConfigStore, row


@pytest.fixture(autouse=True)
def _schema_is_current(monkeypatch):
    """These boots run on fake connections; the schema check has tests of its own."""
    monkeypatch.setattr(bootstrap, "require_schema", AsyncMock())
    # So has the native accounting schema check (test_accounting_currency_postgres).
    monkeypatch.setattr(bootstrap, "require_accounting_schema", AsyncMock())


@pytest.fixture
def boot_env(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_ENABLED", "true")
    monkeypatch.setenv("JWT_SECRET_KEY", "env-jwt")
    monkeypatch.setenv("API_KEY_SECRET", "env-api")
    monkeypatch.delenv("DB_STORE_FULL_CONTENT", raising=False)
    monkeypatch.setattr(bootstrap, "_CONFIG_LOAD_RETRY_DELAY", 0)
    get_settings.cache_clear()


def _connection() -> MagicMock:
    connection = MagicMock()
    connection.close = AsyncMock()
    connection.execute = AsyncMock()
    connection.fetch = AsyncMock(return_value=[])
    transaction = AsyncMock()
    transaction.__aenter__ = AsyncMock(return_value=transaction)
    transaction.__aexit__ = AsyncMock(return_value=False)
    connection.transaction = MagicMock(return_value=transaction)
    return connection


@pytest.mark.asyncio
async def test_a_refused_generation_stops_startup_without_retrying(boot_env, monkeypatch) -> None:
    monkeypatch.delenv("API_KEY_SECRET")
    connection = _connection()
    connect = AsyncMock(return_value=connection)
    monkeypatch.setattr(bootstrap, "connect_app_config", connect)
    monkeypatch.setattr(
        bootstrap, "AppConfigStore", lambda conn: FakeAppConfigStore(api_keys_exist=True)
    )

    with pytest.raises(app_config.ConfigBootstrapError):
        await bootstrap._load_app_config()

    assert connect.await_count == 1
    connection.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_database_free_gateway_never_connects(boot_env, monkeypatch) -> None:
    monkeypatch.setenv("DB_ENABLED", "false")
    connect = AsyncMock()
    monkeypatch.setattr(bootstrap, "connect_app_config", connect)

    await bootstrap._load_app_config()

    connect.assert_not_awaited()


@pytest.mark.asyncio
async def test_database_pools_receive_the_stored_erasure_secret(boot_env, monkeypatch) -> None:
    """The pool owner verifies the erasure fingerprint using the stored secret."""
    store = FakeAppConfigStore(
        [
            row("ERASURE_FENCE_SECRET", "stored-fence-secret", secret=True),
        ]
    )
    monkeypatch.setattr(bootstrap, "connect_app_config", AsyncMock(return_value=_connection()))
    monkeypatch.setattr(bootstrap, "AppConfigStore", lambda conn: store)
    # Record the constructor call, then fail it: the gateway runs on without a database.
    pools = MagicMock(side_effect=RuntimeError("not in this test"))
    monkeypatch.setattr(bootstrap, "DatabasePools", pools)
    monkeypatch.setattr(bootstrap, "_init_router_and_models", AsyncMock(return_value=({}, [])))
    monkeypatch.setattr(bootstrap, "_apply_routing_manager", MagicMock(return_value=None))

    services = await bootstrap.initialize()
    await bootstrap.shutdown(services)

    kwargs = pools.call_args.kwargs
    assert kwargs["fence_secret"] == "stored-fence-secret"


@pytest.mark.asyncio
async def test_boot_wires_runtime_import_setup_state_and_refresh_loops(
    boot_env, monkeypatch
) -> None:
    store = FakeAppConfigStore([row("DB_STORE_FULL_CONTENT", "true")])
    monkeypatch.setattr(bootstrap, "connect_app_config", AsyncMock(return_value=_connection()))
    monkeypatch.setattr(bootstrap, "AppConfigStore", lambda conn: store)

    db_pools = AsyncMock()
    db_pools.fence_secret = postgres.FENCE_SECRET
    db_pools.request_pool = object()
    db_pools.pool = MagicMock()
    connection = AsyncMock()
    connection.fetch.return_value = []
    connection.execute.return_value = "INSERT 0 0"
    db_pools.pool.acquire.return_value.__aenter__.return_value = connection
    monkeypatch.setattr(bootstrap, "_init_db_pools", MagicMock(return_value=db_pools))
    monkeypatch.setattr(bootstrap, "_init_router_and_models", AsyncMock(return_value=({}, [])))
    monkeypatch.setattr(bootstrap, "_apply_routing_manager", MagicMock(return_value=None))
    pg_store = MagicMock(return_value=AsyncMock())
    monkeypatch.setattr(bootstrap, "PostgresOperationalStore", pg_store)
    operational_store = MagicMock()
    operational_store.list_settings = AsyncMock(return_value=[])
    operational_store.get_setting = AsyncMock(return_value=None)
    monkeypatch.setattr(
        bootstrap, "CachedOperationalStore", MagicMock(return_value=operational_store)
    )
    monkeypatch.setattr(bootstrap, "ResponseStore", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr(bootstrap, "BatchStore", MagicMock(return_value=AsyncMock()))
    import_environment_values = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "serving.config.runtime_settings.import_environment_values", import_environment_values
    )
    init_setup_state = AsyncMock()
    monkeypatch.setattr(bootstrap, "init_setup_state", init_setup_state)

    services = await bootstrap.initialize()
    try:
        assert pg_store.call_args.args == (db_pools.pool,)
        assert pg_store.call_args.kwargs["request_pool"] is db_pools.request_pool
        assert pg_store.call_args.kwargs["fence_secret"] == db_pools.fence_secret
        assert services.log_store.fence_secret == db_pools.fence_secret
        assert services.log_store.pool is db_pools.pool
        assert services.log_store.store_full_prompts is True
        import_environment_values.assert_awaited_once_with(db_pools.pool)
        init_setup_state.assert_awaited_once_with(operational_store)
        operational_store.list_settings.assert_awaited()  # one-query warmup
        assert app_config._STATE.store is not None
        assert app_config._STATE.refresh_task is not None
        assert services.runtime_settings._refresh_task is not None
    finally:
        await bootstrap.shutdown(services)

    assert app_config._STATE.refresh_task is None
    assert services.runtime_settings._refresh_task is None


def _boot_with_stored(monkeypatch, store: FakeAppConfigStore) -> None:
    monkeypatch.setattr(bootstrap, "connect_app_config", AsyncMock(return_value=_connection()))
    monkeypatch.setattr(bootstrap, "AppConfigStore", lambda conn: store)
    monkeypatch.setattr(bootstrap, "_init_db_pools", MagicMock(return_value=None))
    monkeypatch.setattr(bootstrap, "_init_router_and_models", AsyncMock(return_value=({}, [])))
    monkeypatch.setattr(bootstrap, "_apply_routing_manager", MagicMock(return_value=None))
    monkeypatch.setattr(bootstrap, "init_setup_state", AsyncMock())

    async def no_database(self):
        raise alert_history_runtime.HistoryUnavailable("database_unavailable")

    monkeypatch.setattr(alert_history_runtime.AlertHistoryRuntime, "_get_pool", no_database)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored,captures",
    [([], True), ([row("ALERT_HISTORY_ENABLED", "false")], False)],
    ids=["nothing-configured", "stored-false"],
)
async def test_boot_with_a_database_records_alert_history_unless_turned_off(
    boot_env, monkeypatch, stored, captures
) -> None:
    for key in (
        "ALERT_HISTORY_ENABLED",
        "ALERT_HISTORY_READ_CREDENTIALS",
        "ALERT_HISTORY_WRITER_CREDENTIALS",
    ):
        monkeypatch.delenv(key, raising=False)
    _boot_with_stored(monkeypatch, FakeAppConfigStore(stored))

    services = await bootstrap.initialize()
    try:
        history = alert_history_runtime.get_runtime()
        assert history is not None and history.has_database
        assert history.enabled is captures
        assert (alert_history_hooks.active() is not None) is captures
    finally:
        await bootstrap.shutdown(services)

    assert alert_history_runtime.get_runtime() is None
    assert alert_history_hooks.active() is None


# --- an environment value that is not valid ---------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored,reachable,remedy",
    [
        ([], True, "manage set TRUSTED_PROXIES VALUE`, then"),
        ([row("TRUSTED_PROXIES", "also-not-a-cidr")], True, "manage set TRUSTED_PROXIES"),
        ([], False, "once the database can be reached"),
    ],
)
async def test_startup_refuses_an_invalid_environment_value_nothing_replaces(
    boot_env, monkeypatch, stored, reachable, remedy
) -> None:
    monkeypatch.setenv("TRUSTED_PROXIES", "not-a-cidr")
    get_settings.cache_clear()
    store = FakeAppConfigStore(stored)
    connect = AsyncMock(return_value=_connection()) if reachable else AsyncMock(side_effect=OSError)
    monkeypatch.setattr(bootstrap, "connect_app_config", connect)
    monkeypatch.setattr(bootstrap, "AppConfigStore", lambda conn: store)

    await bootstrap._load_app_config()
    with pytest.raises(app_config.ConfigBootstrapError) as excinfo:
        app_config.require_valid_environment()

    assert "TRUSTED_PROXIES: trusted_proxies entry 'not-a-cidr'" in str(excinfo.value)
    assert remedy in str(excinfo.value)
    # Never imported: stored, it would outlive a corrected environment.
    assert store.rows.get("TRUSTED_PROXIES") == (stored[0] if stored else None)


def _cloudflare_environment(monkeypatch) -> None:
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUST_CLOUDFLARE_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_CLOUDFLARE_NETWORKS", "not-a-cidr")
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_a_stored_value_a_rule_depends_on_lets_startup_past_the_environment(
    boot_env, monkeypatch, caplog
) -> None:
    """Cloudflare trust needs its networks; the stored ones apply before the rule is judged."""
    _cloudflare_environment(monkeypatch)
    store = FakeAppConfigStore([row("TRUSTED_CLOUDFLARE_NETWORKS", "173.245.48.0/20")])
    monkeypatch.setattr(bootstrap, "connect_app_config", AsyncMock(return_value=_connection()))
    monkeypatch.setattr(bootstrap, "AppConfigStore", lambda conn: store)

    await bootstrap._load_app_config()
    with caplog.at_level("WARNING", logger="serving.config.app_config"):
        app_config.require_valid_environment()

    settings = get_settings()
    assert settings.trust_cloudflare_headers is True
    assert settings.trusted_cloudflare_networks == "173.245.48.0/20"
    assert [str(network) for network in settings.trusted_cloudflare_parsed] == ["173.245.48.0/20"]
    assert "Ignoring TRUSTED_CLOUDFLARE_NETWORKS from the environment" in caplog.text


@pytest.mark.asyncio
async def test_a_runtime_switch_is_not_offered_to_the_manage_command(boot_env, monkeypatch) -> None:
    """USER_AUTH_ENABLED lives on the Settings tab: the command would refuse it."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "maybe")
    get_settings.cache_clear()
    monkeypatch.setattr(bootstrap, "connect_app_config", AsyncMock(return_value=_connection()))
    monkeypatch.setattr(bootstrap, "AppConfigStore", lambda conn: FakeAppConfigStore())

    await bootstrap._load_app_config()
    with pytest.raises(app_config.ConfigBootstrapError) as excinfo:
        app_config.require_valid_environment()

    assert "USER_AUTH_ENABLED:" in str(excinfo.value)
    assert "manage" not in str(excinfo.value)


def test_startup_checks_the_environment_right_after_loading_the_configuration() -> None:
    """Pins the wiring: before the auth secrets, and before anything else starts."""
    import inspect

    source = inspect.getsource(bootstrap.initialize)
    load = source.index("await _load_app_config()")
    check = source.index("app_config.require_valid_environment()")
    secrets = source.index("validate_auth_secrets")
    assert load < check < secrets
    assert source[load:check].count("\n") <= 4
