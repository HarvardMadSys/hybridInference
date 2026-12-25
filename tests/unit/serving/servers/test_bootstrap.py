"""Tests for bootstrap module."""

import asyncio
import contextlib
import dataclasses
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

# Add project root to Python path
project_root = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(project_root))

from pathlib import Path

import pytest

from routing.routers import FixedRouter, RouteConfig
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.config import app_config
from serving.config.model_visibility import ModelVisibilityResolver
from serving.routing_runtime.bundle import LiveRoutingTable, PublishedModelBundle
from serving.routing_runtime.refresh import (
    _reload_effective_route_state,
    reload_effective_route_resolvers,
)
from serving.routing_runtime.seeding import spec_from_existing_adapter
from serving.routing_runtime.snapshot import SnapshotStamp
from serving.routing_runtime.specs import CompiledEndpoint
from serving.servers import bootstrap
from serving.servers.deps import AppServices
from serving.servers.registry import ModelRegistrationInfo
from tests.fixtures import postgres
from tests.fixtures.app_config_store import RoutingConfigStore, with_empty_routing_reads
from tests.fixtures.application_documents import seed_models
from tests.fixtures.routing_runtime import make_catalog_endpoint


@pytest.fixture(autouse=True)
def _schema_is_current(monkeypatch):
    """These boots run on fake connections; the schema check has tests of its own.

    So does the read of the spend accounting mode, which these leave local.
    """
    from serving.shared_spend import mode as spend_mode

    monkeypatch.setattr(bootstrap, "require_schema", AsyncMock())
    monkeypatch.setattr(spend_mode, "load", AsyncMock(return_value="local"))
    # So has the native accounting schema check (test_accounting_currency_postgres).
    monkeypatch.setattr(bootstrap, "require_accounting_schema", AsyncMock())


def _mock_db_pools() -> AsyncMock:
    """Provide both pool handles and the secret validated at startup."""
    return AsyncMock(pool=object(), request_pool=object(), fence_secret=postgres.FENCE_SECRET)


def _mock_routewise(*, config: RouteWiseConfig | None = None) -> MagicMock:
    """Return a strict RouteWise double with production-shaped configuration."""
    router = MagicMock(spec=RouteWiseRouter)
    router.config = config or RouteWiseConfig()
    return router


def _published_routewise_bundle(
    model_id: str,
    router_obj: Any,
    *,
    aliases: tuple[str, ...] = (),
    port: int = 15390,
) -> PublishedModelBundle:
    """Build a representative published RouteWise bundle for startup restore tests."""
    ep = make_catalog_endpoint(f"r-{model_id}", port, model_id=model_id)
    route = RouteConfig(
        adapters=[(ep, 1.0)],
        canonical_model_id=model_id,
        required_role="free",
        published=True,
    )
    route_table = FixedRouter()
    route_table.register_route(
        model_id,
        [(ep, 1.0)],
        aliases=list(aliases),
        required_role="free",
        published=True,
    )
    spec = spec_from_existing_adapter(
        model_id=model_id,
        model_type="chat",
        route_id=f"r-{model_id}",
        endpoint_id=ep.config.endpoint_id,
        weight=1.0,
        adapter=ep,
        origin="runtime_candidate",
    )
    return PublishedModelBundle(
        model_id=model_id,
        model_type="chat",
        origin="runtime",
        aliases=aliases,
        required_role="free",
        strategy="routewise",
        stamp=SnapshotStamp(
            epoch="boot-restore-test",
            model_revision=1,
            provider_revision=1,
            routewise_defaults_revision=0,
        ),
        endpoints=(
            CompiledEndpoint(
                spec=spec,
                fingerprint=spec.adapter_fingerprint(),
                adapter=ep,
                reused=False,
            ),
        ),
        route=route,
        route_table=route_table,
        router=router_obj,
    )


def _register_catalog_model(info: Any, *, port: int = 15391) -> Any:
    """Build a fake ``_init_router_and_models`` that stages a published route for *info*."""

    async def _init(router: FixedRouter, *_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], Any]:
        ep = make_catalog_endpoint(f"r-{info.model_id}", port, model_id=info.model_id)
        router.register_route(
            info.model_id,
            [(ep, 1.0)],
            aliases=list(getattr(info, "aliases", ()) or ()),
            published=True,
        )
        return {}, [info]

    return _init


@contextmanager
def _provider_stats_startup(*, scheduler, backfill_missing, backfill_token_columns):
    """Stub a database-backed initialize() around its provider-stats backfill.

    The stores and the email scheduler are doubles, ``scheduler`` is what
    ``get_scheduler()`` reports, and the two backfills are replaced. Yields
    the pool the backfills should be handed.
    """
    db_pools = _mock_db_pools()
    cached_store = MagicMock()
    cached_store.get_setting = AsyncMock(return_value=None)
    with (
        patch("serving.servers.bootstrap._init_db_pools", return_value=db_pools),
        patch(
            "serving.servers.bootstrap._init_router_and_models",
            new=AsyncMock(return_value=({}, [])),
        ),
        patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
        patch("serving.servers.bootstrap.PostgresOperationalStore", return_value=AsyncMock()),
        patch("serving.servers.bootstrap.CachedOperationalStore", return_value=cached_store),
        patch("serving.servers.bootstrap.ResponseStore", return_value=AsyncMock()),
        patch("serving.servers.bootstrap.BatchStore", return_value=AsyncMock()),
        patch("serving.servers.bootstrap.email_scheduler.start_scheduler"),
        patch(
            "serving.servers.bootstrap.email_scheduler.rehydrate_scheduled_broadcasts",
            new=AsyncMock(),
        ),
        patch(
            "serving.servers.bootstrap.email_scheduler.get_scheduler",
            return_value=scheduler,
        ),
        patch("serving.admin.provider_stats_rollup.backfill_missing", new=backfill_missing),
        patch(
            "serving.admin.provider_stats_rollup.backfill_token_columns",
            new=backfill_token_columns,
        ),
    ):
        yield db_pools.pool


async def _until_awaited(mock: AsyncMock) -> None:
    """Let startup's background tasks run until *mock* has been awaited."""
    for _ in range(50):
        if mock.await_count:
            return
        await asyncio.sleep(0)


class TestBootstrapInitialization:
    """Test bootstrap initialization functions."""

    @pytest.mark.asyncio
    async def test_missing_accounting_schema_aborts_before_serving(self, mock_env, monkeypatch):
        """A ledger without its native columns stops startup at once: no retry, no serving."""
        from serving.storage.accounting_schema import AccountingSchemaUnavailable

        pools = _mock_db_pools()
        check = AsyncMock(side_effect=AccountingSchemaUnavailable("native columns missing"))
        monkeypatch.setattr(bootstrap, "require_accounting_schema", check)
        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=pools),
            patch("serving.servers.bootstrap._init_router_and_models", new=AsyncMock()) as models,
            pytest.raises(AccountingSchemaUnavailable, match="native columns missing"),
        ):
            await bootstrap.initialize()
        pools.initialize.assert_awaited_once()
        check.assert_awaited_once_with(pools.pool)
        pools.cleanup.assert_awaited_once()
        models.assert_not_awaited()

    async def test_a_transient_schema_check_failure_closes_the_pools_before_retry(
        self, mock_env, monkeypatch
    ):
        """Do not replace a pair of open pools when retrying a startup check."""
        from serving.storage.accounting_schema import AccountingSchemaUnavailable

        pools = _mock_db_pools()
        monkeypatch.setattr(bootstrap, "_init_db_pools", lambda: pools)
        monkeypatch.setattr(
            bootstrap,
            "require_accounting_schema",
            AsyncMock(side_effect=[ConnectionError(), AccountingSchemaUnavailable("stop")]),
        )
        with (
            patch("serving.servers.bootstrap.asyncio.sleep", new=AsyncMock()),
            pytest.raises(AccountingSchemaUnavailable),
        ):
            await bootstrap.initialize()

        assert [name for name, *_ in pools.method_calls] == [
            "initialize",
            "cleanup",
            "initialize",
            "cleanup",
        ]

    @pytest.mark.asyncio
    async def test_routewise_settings_apply_continues_after_one_router_fails(
        self,
        monkeypatch,
    ):
        resolver = MagicMock()
        registry = MagicMock()
        registry.configured_model_ids.return_value = ["model-a", "model-b"]
        registry.registered_models.return_value = {}
        registry.canonical_model_id.side_effect = lambda model_id: model_id
        routers = {
            "model-a": RouteWiseRouter(),
            "model-b": RouteWiseRouter(),
        }
        registry.get_cached_router.side_effect = routers.get
        apply_settings = AsyncMock(side_effect=[RuntimeError("model-a apply failed"), None])
        monkeypatch.setattr(
            bootstrap,
            "apply_routewise_settings_to_router",
            apply_settings,
        )

        with pytest.raises(RuntimeError, match="model-a apply failed"):
            await bootstrap._apply_cached_routewise_model_settings(
                resolver,
                registry,
                {},
            )

        assert [call.args[2] for call in apply_settings.await_args_list] == [
            "model-a",
            "model-b",
        ]

    @pytest.mark.asyncio
    async def test_reload_effective_route_state_retries_failed_rebuild(self):
        resolver = SimpleNamespace(load_all=AsyncMock(side_effect=[True, False]))
        registry = MagicMock()
        registry.refresh_route_tables.side_effect = [RuntimeError("rebuild failed"), None]

        with pytest.raises(RuntimeError, match="rebuild failed"):
            await _reload_effective_route_state(resolver, registry)

        assert await _reload_effective_route_state(resolver, registry) is True
        assert registry.refresh_route_tables.call_count == 2

    @pytest.mark.parametrize(
        "attr", ["weight_override_resolver", "route_state_resolver", "disabled_provider_resolver"]
    )
    async def test_admin_reload_waits_for_a_reload_in_flight(self, attr):
        """Validation must read after an in-flight refresh has published its snapshot."""
        started, release = asyncio.Event(), asyncio.Event()
        events = []

        async def load_all():
            events.append("read")
            started.set()
            await release.wait()
            return True

        registry = SimpleNamespace(refresh_route_tables=lambda: events.append("rebuild"))
        services = SimpleNamespace(
            model_router_registry=registry, **{attr: SimpleNamespace(load_all=load_all)}
        )
        refresh = asyncio.create_task(reload_effective_route_resolvers(services))
        await asyncio.wait_for(started.wait(), timeout=5)
        # Release the refresh only after the admin path has attempted to reload.
        asyncio.get_running_loop().call_soon(release.set)
        await reload_effective_route_resolvers(services)
        await refresh
        assert events == ["read", "rebuild", "read", "rebuild"]

    @pytest.mark.asyncio
    async def test_initialize_with_database(self, mock_env, monkeypatch):
        """Test initialization with PostgreSQL database enabled."""
        monkeypatch.setenv("DB_ENABLED", "true")
        monkeypatch.setenv("DB_HOST", "testhost")
        monkeypatch.setenv("DB_NAME", "testdb")
        monkeypatch.setenv("DB_USER", "testuser")
        monkeypatch.setenv("DB_PASSWORD", "testpass")

        with (
            # The configuration load has its own coverage; here there is no
            # database to load it from.
            patch("serving.servers.bootstrap._load_app_config", new=AsyncMock()),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [])),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch("serving.servers.bootstrap.DatabasePools") as MockPools,
            patch("serving.servers.bootstrap.PostgresOperationalStore") as MockPGOp,
            patch("serving.servers.bootstrap.ResponseStore", return_value=AsyncMock()),
            patch("serving.servers.bootstrap.BatchStore", return_value=AsyncMock()),
        ):
            pools = _mock_db_pools()
            MockPools.return_value = pools

            mock_pg_op = AsyncMock()
            mock_pg_op.get_setting.return_value = None
            MockPGOp.return_value = mock_pg_op

            services = await bootstrap.initialize()

            assert services.db_pools is not None
            pools.initialize.assert_awaited_once()
            mock_pg_op.initialize.assert_called_once()
            assert isinstance(services.model_visibility_resolver, ModelVisibilityResolver)
            # Kept, so that shutdown can stop them before the pools close.
            assert services.lab_machine_refresh_task is not None
            assert services.batch_route_refresh_task is not None

    @pytest.mark.asyncio
    async def test_initialize_attaches_model_visibility_resolver_when_operational_store_exists(
        self, mock_env
    ):
        """Missing RouteWise leaves the other operational store resolvers available."""
        db_pools = _mock_db_pools()

        with (
            patch.object(bootstrap, "ROUTEWISE_AVAILABLE", False),
            patch.object(bootstrap, "RouteWiseSettingsResolver") as routewise_resolver,
            patch("serving.servers.bootstrap._init_db_pools", return_value=db_pools),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [])),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch("serving.servers.bootstrap.PostgresOperationalStore") as MockPGOp,
            patch("serving.servers.bootstrap.CachedOperationalStore") as MockCachedStore,
            patch("serving.servers.bootstrap.ResponseStore", return_value=AsyncMock()),
            patch("serving.servers.bootstrap.BatchStore", return_value=AsyncMock()),
        ):
            mock_pg_op = AsyncMock()
            MockPGOp.return_value = mock_pg_op
            cached_store = MagicMock()
            cached_store.get_setting = AsyncMock(return_value=None)
            MockCachedStore.return_value = cached_store

            services = await bootstrap.initialize()

            assert services.operational_store is cached_store
            routewise_resolver.assert_not_called()
            assert services.routewise_settings_resolver is None
            assert isinstance(services.model_visibility_resolver, ModelVisibilityResolver)
            assert services.model_visibility_resolver._store is cached_store

    @pytest.mark.asyncio
    async def test_initialize_logs_warning_when_model_visibility_resolver_init_fails(
        self, mock_env
    ):
        """Resolver initialization failures should be non-fatal."""
        db_pools = _mock_db_pools()

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=db_pools),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [])),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch("serving.servers.bootstrap.PostgresOperationalStore") as MockPGOp,
            patch("serving.servers.bootstrap.CachedOperationalStore") as MockCachedStore,
            patch("serving.servers.bootstrap.ResponseStore", return_value=AsyncMock()),
            patch("serving.servers.bootstrap.BatchStore", return_value=AsyncMock()),
            patch(
                "serving.servers.bootstrap.ModelVisibilityResolver",
                side_effect=RuntimeError("boom"),
            ),
            patch("serving.servers.bootstrap.logger") as mock_logger,
        ):
            mock_pg_op = AsyncMock()
            MockPGOp.return_value = mock_pg_op
            cached_store = MagicMock()
            cached_store.get_setting = AsyncMock(return_value=None)
            MockCachedStore.return_value = cached_store

            services = await bootstrap.initialize()

            assert services.model_visibility_resolver is None
            mock_logger.warning.assert_any_call(
                "Model visibility resolver initialization failed: boom"
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scheduler_started", [True, False], ids=["scheduler", "no-scheduler"])
    async def test_initialize_schedules_provider_stats_backfill(
        self, mock_env, monkeypatch, scheduler_started
    ):
        """Startup backfills provider_hourly_stats whether or not APScheduler started.

        The backfill used to sit under the Slack-alerter ``elif``, so it ran
        only when APScheduler failed to start and SLACK_WEBHOOK_URL was set: a
        normal start never seeded the table or filled its token totals.
        """
        # Empty rather than unset, so a developer's .env cannot supply one.
        monkeypatch.setenv("SLACK_WEBHOOK_URL", "")
        backfill_missing = AsyncMock(return_value=0)
        backfill_token_columns = AsyncMock(return_value=0)

        with _provider_stats_startup(
            scheduler=MagicMock() if scheduler_started else None,
            backfill_missing=backfill_missing,
            backfill_token_columns=backfill_token_columns,
        ) as pool:
            await bootstrap.initialize()
            await _until_awaited(backfill_token_columns)

        backfill_missing.assert_awaited_once_with(pool, days=30)
        backfill_token_columns.assert_awaited_once_with(pool, days=30)

    @pytest.mark.asyncio
    async def test_initialize_loads_models_yaml(self, mock_env, temp_models_yaml, monkeypatch):
        """Test that models.yaml is loaded and registered."""
        seed_models(monkeypatch, Path(temp_models_yaml))
        monkeypatch.setenv("LOCAL_DEPLOYMENT_URL", "http://localhost:8001")

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=None),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
        ):
            services = await bootstrap.initialize()

            # Cold-start routes live solely in LiveRoutingTable; legacy mirrors stay empty.
            assert services.router.routes == {}
            assert services.router.embedding_routes == {}
            assert services.embedding_adapters == {}
            bundle = services.live_routing_table.resolve("test-model-1")
            assert bundle is not None
            assert services.live_routing_table.resolve("test-alias-1") is bundle

    @pytest.mark.asyncio
    async def test_initialize_aliases_share_routewise_router_instance(
        self, mock_env, tmp_path, monkeypatch
    ):
        """Regression: an aliased request to a RouteWise model must resolve to
        the SAME stateful router instance as its canonical id.

        ``initialize`` has to pass ``alias_to_model`` into ``ModelRouterRegistry``.
        Without it the registry cannot collapse the alias onto the canonical
        model, so ``get_router(alias)`` builds a *separate*, un-bootstrapped
        RouteWise router (split session/latency state, no donor overrides or log
        warmup) instead of sharing the canonical one.
        """
        from routing.routewise.router import RouteWiseRouter

        models_yaml = tmp_path / "rw_models.yaml"
        models_yaml.write_text(
            """
models:
  - id: rw-model
    name: RW Model
    provider: vllm
    base_url: ${LOCAL_DEPLOYMENT_URL}
    context_length: 8192
    max_output_length: 4096
    router: routewise
    aliases: ["rw-alias"]
    route:
      - kind: vllm
        weight: 1.0
        base_url: ${LOCAL_DEPLOYMENT_URL}
"""
        )
        seed_models(monkeypatch, models_yaml)
        monkeypatch.setenv("LOCAL_DEPLOYMENT_URL", "http://localhost:8001")

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=None),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            # Avoid spawning RouteWise background tasks (sweep / quota refresh).
            patch.object(RouteWiseRouter, "start", new=AsyncMock()),
        ):
            services = await bootstrap.initialize()

        reg = services.model_router_registry
        assert reg is not None
        canonical = reg.get_router("rw-model")
        alias = reg.get_router("rw-alias")
        assert isinstance(canonical, RouteWiseRouter)
        # The alias must not split off a second RouteWise instance.
        assert alias is canonical
        assert alias.concurrency_pools is canonical.concurrency_pools
        # Startup composes Fixed and RouteWise around one process-scoped
        # registry so circuit/availability state cannot split by strategy.
        assert canonical._health_registry is services.router._health_registry

    @pytest.mark.asyncio
    async def test_router_failure_removes_embedding_dispatch_and_gate(self, mock_env, monkeypatch):
        from routing.model_router_registry import ModelRouterRegistry
        from serving.config import app_config

        models = [
            {
                "id": name,
                "aliases": [name + "-alias"],
                "type": "embedding",
                "provider": "vllm",
                "base_url": "http://localhost:9/v1",
            }
            for name in ("bad", "good")
        ]
        monkeypatch.setenv("MODEL_CATALOG", json.dumps({"models": models}))
        original = ModelRouterRegistry.get_router

        def fail_one(registry, model_id):
            if model_id == "bad":
                raise ValueError("private adapter details")
            return original(registry, model_id)

        monkeypatch.setattr(ModelRouterRegistry, "get_router", fail_one)
        with patch.object(bootstrap, "_init_db_pools", return_value=None):
            services = await bootstrap.initialize()
            try:
                assert services.embedding_adapters == {}
                assert services.router.embedding_routes == {}
                snap = services.routing_reconciler.readonly_snapshot()
                assert set(dict(snap.embedding_entries())) == {"good", "good-alias"}
                assert services.live_routing_table.resolve("bad") is None
                assert services.live_routing_table.resolve("bad-alias") is None
                for name in ("bad", "bad-alias"):
                    assert not services.model_router_registry.has_model(name)
                entry = next(
                    e for e in app_config.describe()["entries"] if e["key"] == "MODEL_CATALOG"
                )
                assert "model 'bad'" in entry["invalid"]
                assert "private adapter details" not in entry["invalid"]
            finally:
                await bootstrap.shutdown(services)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("remote_strategy", ["fixed", "routewise"])
    async def test_nimbus_manages_remote_pool_through_its_owner(
        self, mock_env, monkeypatch, remote_strategy
    ):
        params = {"cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0}}
        if remote_strategy == "routewise":
            params["routewise"] = {"envelope_bootstrap_donor_models": ["donor"]}
        catalog = {
            "models": [
                {
                    "id": "model-a",
                    "provider": "sglang",
                    "router": "nimbus",
                    "aliases": ["alias-a"],
                    "router_params": params,
                    "route": [
                        {
                            "kind": "sglang",
                            "base_url": "https://engine.example/v1",
                            "deployment_type": "self_hosted",
                            "admission": "nimbus",
                            "admission_lease_socket": "/run/nimbus/test.sock",
                        },
                        {
                            "kind": "openai_compat",
                            "base_url": "https://provider.example/v1",
                            "deployment_type": "provider_api",
                        },
                    ],
                }
            ]
        }
        monkeypatch.setenv("MODEL_CATALOG", json.dumps(catalog))
        with (
            patch.object(bootstrap, "_init_db_pools", return_value=None),
            patch.object(
                bootstrap, "_bootstrap_routewise_from_logs", new_callable=AsyncMock
            ) as logs,
            patch.object(
                bootstrap, "_bootstrap_routewise_from_probe_samples", new_callable=AsyncMock
            ) as probes,
            patch.object(
                RouteWiseRouter, "start", new_callable=AsyncMock, return_value=True
            ) as start,
            patch.object(RouteWiseRouter, "stop", new_callable=AsyncMock) as stop,
        ):
            services = await bootstrap.initialize()
            try:
                registry = services.model_router_registry
                owner = registry.get_router("alias-a")
                inner = owner.cloud_routewise_router
                assert registry.nimbus_uses_routewise("alias-a") == (remote_strategy == "routewise")
                assert registry.get_configured_routewise_params("alias-a") == params.get(
                    "routewise", {}
                )
                assert services.managed_routers == [owner]
                assert await owner.start() is False
                if remote_strategy == "routewise":
                    assert isinstance(inner, RouteWiseRouter)
                    assert inner._health_registry is services.router._health_registry
                    assert logs.await_args.args[1:] == (
                        [inner],
                        {id(inner): {"model-a", "alias-a"}},
                        {id(inner): {"donor": "model-a"}},
                    )
                    assert probes.await_args.args[1:] == (
                        [inner],
                        {id(inner): {"model-a", "alias-a"}},
                    )
                    bootstrap._collect_routewise_runtime_routers(
                        registry, {"model-a"}, services.managed_routers
                    )
                    assert services.managed_routers == [owner]
                else:
                    assert inner is None
                    assert logs.await_args.args[1:] == ([], {}, {})
                    assert probes.await_args.args[1:] == ([], {})
            finally:
                await bootstrap.shutdown(services)
            assert (
                start.await_count
                == stop.await_count
                == (1 if remote_strategy == "routewise" else 0)
            )

    @pytest.mark.asyncio
    async def test_initialize_constructs_user_concurrency_limiter(self, mock_env):
        """services.user_concurrency_limiter must be a UserConcurrencyLimiter
        with caps for free/pro/internal/admin."""
        from serving.servers.concurrency import UNLIMITED_CONCURRENCY, UserConcurrencyLimiter

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [])),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
        ):
            services = await bootstrap.initialize()

            assert isinstance(services.user_concurrency_limiter, UserConcurrencyLimiter)
            limiter = services.user_concurrency_limiter
            for role in ("trial", "free", "pro", "internal"):
                granted, cap, _ = await limiter.try_acquire(f"u-{role}", role, False)
                assert granted
                assert cap >= 1
            # is_admin=True must yield the admin cap: the unlimited sentinel (0)
            granted, cap, label = await limiter.try_acquire("admin-user", "free", True)
            assert granted
            assert cap == UNLIMITED_CONCURRENCY
            assert label == "admin"

    @pytest.mark.asyncio
    async def test_initialize_with_routing_manager(self, mock_env, temp_routing_yaml, monkeypatch):
        """Test initialization with routing manager."""
        monkeypatch.setenv(
            "ROUTING_POLICY",
            __import__("json").dumps(
                __import__("yaml").safe_load(Path(temp_routing_yaml).read_text())
            ),
        )
        monkeypatch.setenv("LOCAL_DEPLOYMENT_URL", "http://localhost:8001")

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [])),
            ),
        ):
            services = await bootstrap.initialize()

            # Routing manager should be initialized
            assert services.routing_manager is not None

    @pytest.mark.asyncio
    async def test_initialize_does_not_start_routewise_until_bootstrap_succeeds(self, mock_env):
        """A later bootstrap failure must not leave the RouteWise sweep task running."""
        mock_routewise = _mock_routewise()
        mock_routewise.start = AsyncMock()

        info = MagicMock()
        info.model_id = "m"
        info.aliases = []
        info.router = "routewise"
        info.router_params = None

        # A spec-backed instance keeps the production isinstance boundary honest.
        registry_instance = MagicMock()
        registry_instance._cache = {"m": mock_routewise}
        registry_instance.get_router = MagicMock(return_value=mock_routewise)
        registry_instance.get_cached_router.side_effect = registry_instance._cache.get
        registry_instance.get_router_name.return_value = "routewise"
        registry_instance.managed_routers.return_value = []
        registry_instance.runtime_override_for_router.return_value = None

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                side_effect=_register_catalog_model(info),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch(
                "serving.servers.bootstrap.ModelRouterRegistry",
                return_value=registry_instance,
            ),
            patch(
                "serving.servers.bootstrap.AsyncHTTPClient.shared",
                side_effect=RuntimeError("boom after routewise init"),
            ),
            pytest.raises(RuntimeError, match="boom after routewise init"),
        ):
            await bootstrap.initialize()

        mock_routewise.start.assert_not_called()

    @pytest.mark.asyncio
    async def test_initialize_fails_when_routewise_returns_same_named_object(self, mock_env):
        """A declared strategy cannot satisfy RouteWise using only its class name."""
        same_named_router = type("RouteWiseRouter", (), {})()
        info = ModelRegistrationInfo(model_id="m", router="routewise")
        registry_instance = MagicMock()
        registry_instance.get_router.return_value = same_named_router
        registry_instance.get_router_name.return_value = "routewise"
        registry_instance.managed_routers.return_value = []

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [info])),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch(
                "serving.servers.bootstrap.ModelRouterRegistry",
                return_value=registry_instance,
            ),
            pytest.raises(
                TypeError,
                match="routewise strategy returned RouteWiseRouter for model 'm'",
            ),
        ):
            await bootstrap.initialize()

    def test_collect_restored_routewise_rejects_same_named_object(self):
        """The dedicated type error lets DB restore escape its best-effort catch."""
        same_named_router = type("RouteWiseRouter", (), {})()
        registry_instance = MagicMock()
        registry_instance.get_router.return_value = same_named_router

        with pytest.raises(
            bootstrap._RouteWiseRouterTypeError,
            match="restored routewise strategy returned RouteWiseRouter for model 'runtime-m'",
        ):
            bootstrap._collect_routewise_runtime_routers(
                registry_instance,
                {"runtime-m"},
                [],
            )

    @pytest.mark.asyncio
    async def test_initialize_bootstraps_restored_runtime_routewise_before_start(self, mock_env):
        """Runtime-restored RouteWise models should replay DB logs before start()."""
        events: list[str] = []
        runtime_routewise = _mock_routewise()
        runtime_routewise.start = AsyncMock(side_effect=lambda: events.append("start"))
        runtime_routewise.bootstrap_from_probe_rows.return_value = {
            "rows": 0,
            "latency_events": 0,
            "latency_prior_samples": 0,
        }

        registry_instance = MagicMock()
        registry_instance.get_router = MagicMock(return_value=runtime_routewise)
        registry_instance.managed_routers.return_value = []
        registry_instance.configured_model_ids.return_value = []
        registry_instance.registered_models.return_value = {"runtime-m": "RouteWiseRouter"}
        registry_instance.canonical_model_id.side_effect = lambda model_id: model_id
        registry_instance.has_model.return_value = True
        registry_instance.get_configured_routewise_params.return_value = {}
        registry_instance.get_cached_router.return_value = runtime_routewise

        db_pools = _mock_db_pools()
        pg_store = AsyncMock()
        cached_store = MagicMock()
        cached_store.list_settings = AsyncMock(return_value=[])
        cached_store.get_setting = AsyncMock(return_value=None)
        cached_store.list_routewise_probe_samples = AsyncMock(return_value=[])
        log_store = MagicMock()
        runtime_routewise.apply_runtime_overrides.side_effect = lambda **_kwargs: events.append(
            "settings"
        )

        async def record_routewise_bootstrap(
            _log_store, routewise_routers, model_ids_by_router, *_
        ):
            if routewise_routers:
                events.append(
                    "bootstrap:"
                    + ",".join(sorted(model_ids_by_router.get(id(routewise_routers[0]), set())))
                )

        async def record_reconcile_all(self_rec, **_kwargs):
            assert _kwargs.get("start_managed") is False
            assert _kwargs.get("is_cold_start") is True
            events.append("reconcile_all")
            self_rec.live_table.publish(
                _published_routewise_bundle("runtime-m", runtime_routewise),
                services=self_rec.services,
            )
            return set()

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=db_pools),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [])),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch(
                "serving.servers.bootstrap.ModelRouterRegistry",
                return_value=registry_instance,
            ),
            patch("serving.servers.bootstrap.PostgresOperationalStore", return_value=pg_store),
            patch("serving.servers.bootstrap.CachedOperationalStore", return_value=cached_store),
            patch("serving.servers.bootstrap.PostgresLogStore", return_value=log_store),
            patch("serving.servers.bootstrap.ResponseStore", return_value=AsyncMock()),
            patch("serving.servers.bootstrap.BatchStore", return_value=AsyncMock()),
            patch("serving.servers.bootstrap.email_scheduler.start_scheduler"),
            patch(
                "serving.servers.bootstrap.email_scheduler.rehydrate_scheduled_broadcasts",
                new=AsyncMock(),
            ),
            patch("serving.servers.bootstrap.email_scheduler.get_scheduler", return_value=None),
            patch("serving.adapters.dynamic_keys.apply_db_keys_at_boot", new=AsyncMock()),
            patch(
                "serving.routing_runtime.reconciler.RoutingReconciler.reconcile_all",
                new=record_reconcile_all,
            ),
            patch(
                "serving.servers.bootstrap._bootstrap_routewise_from_logs",
                new=AsyncMock(side_effect=record_routewise_bootstrap),
            ) as bootstrap_logs,
        ):
            services = await bootstrap.initialize()

        assert services.managed_routers == [runtime_routewise]
        assert events == ["reconcile_all", "bootstrap:runtime-m", "settings", "start"]
        assert bootstrap_logs.await_count == 1
        runtime_call = bootstrap_logs.await_args_list[0]
        assert runtime_call.args[0] is log_store
        assert runtime_call.args[1] == [runtime_routewise]
        assert runtime_call.args[2] == {id(runtime_routewise): {"runtime-m"}}
        runtime_routewise.attach_operational_store.assert_called_once_with(cached_store)
        runtime_routewise.bootstrap_from_probe_rows.assert_called_once_with([])
        runtime_routewise.set_probe_sample_watermark.assert_called_once_with(0)

    @pytest.mark.asyncio
    async def test_initialize_does_not_start_zero_weight_or_unbundled_registry_routewise_routers(
        self, mock_env, monkeypatch
    ):
        """After seeding, zero-weight and unbundled registry-only routers must never be started."""
        # Part A: Real all-zero-weight catalog model beside a served RouteWise model.
        catalog = {
            "models": [
                {
                    "id": "zero-rw",
                    "aliases": ["zero-rw-alias"],
                    "provider": "vllm",
                    "router": "routewise",
                    "route": [
                        {
                            "kind": "vllm",
                            "weight": 0.0,
                            "base_url": "http://127.0.0.1:15393/v1",
                            "deployment_type": "self_hosted",
                        }
                    ],
                },
                {
                    "id": "served-rw",
                    "aliases": ["served-rw-alias"],
                    "provider": "vllm",
                    "router": "routewise",
                    "route": [
                        {
                            "kind": "vllm",
                            "weight": 1.0,
                            "base_url": "http://127.0.0.1:15394/v1",
                            "deployment_type": "self_hosted",
                        }
                    ],
                },
            ]
        }
        monkeypatch.setenv("MODEL_CATALOG", json.dumps(catalog))
        started: list[RouteWiseRouter] = []

        async def _record_start(router_self: RouteWiseRouter) -> bool:
            started.append(router_self)
            return True

        with (
            patch.object(bootstrap, "_init_db_pools", return_value=None),
            patch.object(bootstrap, "_apply_routing_manager", return_value=None),
            patch.object(
                bootstrap, "_bootstrap_routewise_from_logs", new_callable=AsyncMock
            ) as logs_mock,
            patch.object(
                bootstrap, "_bootstrap_routewise_from_probe_samples", new_callable=AsyncMock
            ) as probes_mock,
            patch.object(RouteWiseRouter, "start", new=_record_start),
            patch.object(RouteWiseRouter, "stop", new_callable=AsyncMock),
        ):
            services = await bootstrap.initialize()
            try:
                registry = services.model_router_registry
                assert registry is not None
                zero_router = registry.get_cached_router("zero-rw")
                served_bundle = services.live_routing_table.resolve("served-rw")
                assert isinstance(zero_router, RouteWiseRouter)
                assert served_bundle is not None
                served_router = served_bundle.router
                assert isinstance(served_router, RouteWiseRouter)
                assert zero_router is not served_router
                assert services.live_routing_table.resolve("zero-rw") is None
                assert services.live_routing_table.resolve("zero-rw-alias") is None
                assert services.managed_routers == [served_router]
                assert started == [served_router]
                assert zero_router not in services.managed_routers
                assert logs_mock.await_args.args[1] == [served_router]
                assert probes_mock.await_args.args[1] == [served_router]
            finally:
                await bootstrap.shutdown(services)

        # Part B: Unbundled registry-only runtime router must stay idle while two published
        # models sharing one RouteWiseRouter deduplicate replay, settings, and start().
        events: list[str] = []
        shared_rw = _mock_routewise()
        shared_rw.start = AsyncMock(side_effect=lambda: events.append("start"))
        shared_rw.bootstrap_from_probe_rows.return_value = {
            "rows": 0,
            "latency_events": 0,
            "latency_prior_samples": 0,
        }
        shared_rw.apply_runtime_overrides.side_effect = lambda **_kwargs: events.append("settings")

        orphan_rw = _mock_routewise()
        orphan_rw.start = AsyncMock(side_effect=lambda: events.append("orphan-start"))
        orphan_rw.apply_runtime_overrides.side_effect = lambda **_kwargs: events.append(
            "orphan-settings"
        )

        registry_b = MagicMock()
        cache_b = {"live-a": shared_rw, "live-b": shared_rw, "orphan-m": orphan_rw}
        registry_b._cache = cache_b
        registry_b.get_router.side_effect = cache_b.__getitem__
        registry_b.get_cached_router.side_effect = cache_b.get
        registry_b.get_router_name.return_value = "routewise"
        registry_b.managed_routers.return_value = [shared_rw, orphan_rw]
        registry_b.configured_model_ids.return_value = ["orphan-m"]
        registry_b.registered_models.return_value = {
            "live-a": "RouteWiseRouter",
            "live-b": "RouteWiseRouter",
            "orphan-m": "RouteWiseRouter",
        }
        registry_b.canonical_model_id.side_effect = lambda mid: mid
        registry_b.has_model.side_effect = lambda mid: mid in cache_b
        registry_b.get_configured_routewise_params.return_value = {}
        registry_b.runtime_override_for_router.return_value = None

        db_pools = _mock_db_pools()
        pg_store = AsyncMock()
        cached_store = MagicMock()
        cached_store.list_settings = AsyncMock(return_value=[])
        cached_store.get_setting = AsyncMock(return_value=None)
        cached_store.list_routewise_probe_samples = AsyncMock(return_value=[])
        log_store = MagicMock()

        async def record_bootstrap(_log_store, routers, model_ids_by_router, *_):
            assert routers == [shared_rw]
            events.append(
                "bootstrap:" + ",".join(sorted(model_ids_by_router.get(id(shared_rw), set())))
            )

        async def publish_only_live(self_rec, **_kwargs):
            events.append("reconcile_all")
            self_rec.live_table.publish(
                _published_routewise_bundle("live-a", shared_rw, port=15395),
                services=self_rec.services,
            )
            self_rec.live_table.publish(
                _published_routewise_bundle("live-b", shared_rw, port=15396),
                services=self_rec.services,
            )
            return set()

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=db_pools),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [])),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch("serving.servers.bootstrap.ModelRouterRegistry", return_value=registry_b),
            patch("serving.servers.bootstrap.PostgresOperationalStore", return_value=pg_store),
            patch("serving.servers.bootstrap.CachedOperationalStore", return_value=cached_store),
            patch("serving.servers.bootstrap.PostgresLogStore", return_value=log_store),
            patch("serving.servers.bootstrap.ResponseStore", return_value=AsyncMock()),
            patch("serving.servers.bootstrap.BatchStore", return_value=AsyncMock()),
            patch("serving.servers.bootstrap.email_scheduler.start_scheduler"),
            patch(
                "serving.servers.bootstrap.email_scheduler.rehydrate_scheduled_broadcasts",
                new=AsyncMock(),
            ),
            patch("serving.servers.bootstrap.email_scheduler.get_scheduler", return_value=None),
            patch("serving.adapters.dynamic_keys.apply_db_keys_at_boot", new=AsyncMock()),
            patch(
                "serving.routing_runtime.reconciler.RoutingReconciler.reconcile_all",
                new=publish_only_live,
            ),
            patch(
                "serving.servers.bootstrap._bootstrap_routewise_from_logs",
                new=AsyncMock(side_effect=record_bootstrap),
            ),
        ):
            services_b = await bootstrap.initialize()

        try:
            assert services_b.managed_routers == [shared_rw]
            assert orphan_rw not in services_b.managed_routers
            orphan_rw.attach_operational_store.assert_not_called()
            orphan_rw.apply_runtime_overrides.assert_not_called()
            orphan_rw.start.assert_not_awaited()
            shared_rw.start.assert_awaited_once()
            assert events == [
                "reconcile_all",
                "bootstrap:live-a,live-b",
                "settings",
                "settings",
                "start",
            ]
        finally:
            if services_b.completions_logger is not None:
                await services_b.completions_logger.stop()
            await services_b.live_routing_table.await_drain_tasks()

        # Part C: Unseeded static injection remains supported before initial seeding completes.
        static_rw = _mock_routewise()
        static_registry = MagicMock()
        static_registry.get_router.return_value = static_rw
        static_registry.get_router_name.return_value = "routewise"
        static_registry.configured_model_ids.return_value = ["static-m"]
        static_registry.registered_models.return_value = {"static-m": "RouteWiseRouter"}
        static_managed: list[Any] = []
        collected, collected_ids, _donors = bootstrap._collect_routewise_from_published(
            LiveRoutingTable(),
            static_registry,
            [ModelRegistrationInfo(model_id="static-m", aliases=["static-a"], router="routewise")],
            static_managed,
        )
        assert collected == [static_rw]
        assert static_managed == [static_rw]
        assert collected_ids == {id(static_rw): {"static-m", "static-a"}}

    @pytest.mark.asyncio
    async def test_routewise_db_bootstrap_replays_recent_logs(self):
        """RouteWise DB bootstrap queries assigned model ids and replays rows."""
        log_store = AsyncMock()
        log_store.get_routewise_bootstrap_rows.side_effect = [
            [{"model_id": "m", "source": "latency"}],
            [{"model_id": "m", "source": "envelope"}],
        ]
        rw = _mock_routewise(
            config=RouteWiseConfig(
                db_bootstrap_max_rows=123,
                latency_window_sec=900.0,
                latency_history_prior_window_sec=3600.0,
                envelope_window_hours=24,
            )
        )
        rw.bootstrap_from_log_rows.return_value = {
            "rows": 1,
            "latency_events": 1,
            "failed_attempts": 0,
            "envelope_samples": 1,
        }

        await bootstrap._bootstrap_routewise_from_logs(
            log_store,
            [rw],
            {id(rw): {"m", "alias"}},
        )

        assert log_store.get_routewise_bootstrap_rows.await_count == 2
        latency_call = log_store.get_routewise_bootstrap_rows.await_args_list[0].kwargs
        envelope_call = log_store.get_routewise_bootstrap_rows.await_args_list[1].kwargs
        assert latency_call["model_ids"] == ["alias", "m"]
        assert envelope_call["model_ids"] == ["alias", "m"]
        assert latency_call["limit"] == 123
        # The envelope pass is bounded too: an unbounded fetch reads every
        # api_logs row in the window at each boot, and it replays token counts
        # only, so it does not ask for the metadata column.
        assert envelope_call["limit"] == 123
        assert envelope_call["include_metadata"] is False
        assert latency_call.get("include_metadata", True) is True
        assert (envelope_call["since"] - latency_call["since"]).total_seconds() < 0
        rw.bootstrap_from_log_rows.assert_any_call(
            [{"model_id": "m", "source": "latency"}],
            include_latency=True,
            include_envelope=False,
        )
        rw.bootstrap_from_log_rows.assert_any_call(
            [{"model_id": "m", "source": "envelope"}],
            include_latency=False,
            include_envelope=True,
            envelope_model_overrides={},
        )

    @pytest.mark.asyncio
    async def test_routewise_envelope_bootstrap_limit_clears_min_samples(self):
        """The replay bound never sits below the calibration threshold.

        envelope_min_samples above db_bootstrap_max_rows would otherwise make
        the replay unable to calibrate, and a quota-only model refused by
        start() cannot boot -- so it never serves the traffic that would fill
        the window either.
        """
        log_store = AsyncMock()
        log_store.get_routewise_bootstrap_rows.side_effect = [[], []]
        rw = _mock_routewise(
            config=RouteWiseConfig(
                db_bootstrap_max_rows=100,
                envelope_min_samples=5000,
                latency_window_sec=900.0,
                envelope_window_hours=24,
            )
        )
        rw.bootstrap_from_log_rows.return_value = {
            "rows": 0,
            "latency_events": 0,
            "failed_attempts": 0,
            "envelope_samples": 0,
        }

        await bootstrap._bootstrap_routewise_from_logs(log_store, [rw], {id(rw): {"m"}})

        latency_call = log_store.get_routewise_bootstrap_rows.await_args_list[0].kwargs
        envelope_call = log_store.get_routewise_bootstrap_rows.await_args_list[1].kwargs
        # The latency pass has no such threshold and stays at the configured cap.
        assert latency_call["limit"] == 100
        assert envelope_call["limit"] == 5000

    @pytest.mark.asyncio
    async def test_routewise_db_bootstrap_swallow_query_failures(self):
        """RouteWise DB bootstrap is best-effort and must not block startup."""
        log_store = AsyncMock()
        log_store.get_routewise_bootstrap_rows.side_effect = RuntimeError("db down")
        rw = _mock_routewise(
            config=RouteWiseConfig(
                db_bootstrap_max_rows=123,
                latency_window_sec=900.0,
                envelope_window_hours=24,
            )
        )

        await bootstrap._bootstrap_routewise_from_logs(
            log_store,
            [rw],
            {id(rw): {"m"}},
        )

        log_store.get_routewise_bootstrap_rows.assert_awaited_once()
        rw.bootstrap_from_log_rows.assert_not_called()

    @pytest.mark.asyncio
    async def test_routewise_db_bootstrap_keeps_latency_when_envelope_fetch_fails(self):
        """Latency warmup survives a later envelope bootstrap query failure."""
        log_store = AsyncMock()
        log_store.get_routewise_bootstrap_rows.side_effect = [
            [{"model_id": "m", "source": "latency"}],
            RuntimeError("db blip"),
        ]
        rw = _mock_routewise(
            config=RouteWiseConfig(
                db_bootstrap_max_rows=123,
                latency_window_sec=900.0,
                envelope_window_hours=24,
            )
        )
        rw.bootstrap_from_log_rows.return_value = {
            "rows": 1,
            "latency_events": 1,
            "failed_attempts": 0,
            "envelope_samples": 0,
        }

        await bootstrap._bootstrap_routewise_from_logs(
            log_store,
            [rw],
            {id(rw): {"m"}},
        )

        assert log_store.get_routewise_bootstrap_rows.await_count == 2
        rw.bootstrap_from_log_rows.assert_called_once_with(
            [{"model_id": "m", "source": "latency"}],
            include_latency=True,
            include_envelope=False,
        )

    @pytest.mark.asyncio
    async def test_probe_bootstrap_reports_missing_required_watermark_method(self):
        """A broken typed router must warn instead of silently skipping its watermark."""
        store = AsyncMock()
        store.list_routewise_probe_samples.return_value = [
            {
                "id": 7,
                "model_id": "m",
                "checked_at": None,
            }
        ]
        rw = _mock_routewise(config=RouteWiseConfig(db_bootstrap_max_rows=10))
        rw.bootstrap_from_probe_rows.return_value = {
            "rows": 1,
            "latency_events": 1,
            "latency_prior_samples": 0,
        }
        rw.set_probe_sample_watermark = None

        with patch("serving.servers.bootstrap.logger") as mock_logger:
            await bootstrap._bootstrap_routewise_from_probe_samples(
                store,
                [rw],
                {id(rw): {"m"}},
            )

        rw.bootstrap_from_probe_rows.assert_called_once()
        mock_logger.warning.assert_called_once_with(
            "RouteWise probe bootstrap failed for models %s",
            ["m"],
            exc_info=True,
        )

    @pytest.mark.asyncio
    async def test_envelope_not_calibrated_aborts_initialization(self, mock_env):
        """An uncalibrated quota envelope must fail boot, not silently start."""
        from routing.routewise.envelope import EnvelopeNotCalibratedError

        mock_routewise = _mock_routewise()
        mock_routewise.start = AsyncMock(
            side_effect=EnvelopeNotCalibratedError("envelope is uncalibrated")
        )

        info = MagicMock()
        info.model_id = "m"
        info.aliases = []
        info.router = "routewise"
        info.router_params = None

        registry_instance = MagicMock()
        registry_instance._cache = {"m": mock_routewise}
        registry_instance.get_router = MagicMock(return_value=mock_routewise)
        registry_instance.get_cached_router.side_effect = registry_instance._cache.get
        registry_instance.get_router_name.return_value = "routewise"
        registry_instance.managed_routers.return_value = []
        registry_instance.runtime_override_for_router.return_value = None

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                side_effect=_register_catalog_model(info),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch(
                "serving.servers.bootstrap.ModelRouterRegistry",
                return_value=registry_instance,
            ),
            patch(
                "serving.servers.bootstrap._bootstrap_routewise_from_logs",
                new=AsyncMock(),
            ),
            pytest.raises(EnvelopeNotCalibratedError, match="uncalibrated"),
        ):
            await bootstrap.initialize()

    @pytest.mark.asyncio
    async def test_failed_runtime_router_override_does_not_fall_back_to_fixed(self, mock_env):
        """A resource-aware runtime override must fail closed at startup."""
        from routing.routewise.envelope import EnvelopeNotCalibratedError

        managed_router = _mock_routewise()
        managed_router.start = AsyncMock(
            side_effect=EnvelopeNotCalibratedError("envelope is uncalibrated")
        )

        info = MagicMock()
        info.model_id = "m"
        info.aliases = []
        info.router = "routewise"
        info.router_params = None

        override = SimpleNamespace(canonical_model_id="m", configured_strategy="fixed")
        registry = MagicMock()
        registry._cache = {"m": managed_router}
        registry.get_router = MagicMock(return_value=managed_router)
        registry.get_cached_router.side_effect = registry._cache.get
        registry.get_router_name.return_value = "routewise"
        registry.managed_routers.return_value = []
        registry.runtime_override_for_router.return_value = override

        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                side_effect=_register_catalog_model(info),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch("serving.servers.bootstrap.ModelRouterRegistry", return_value=registry),
            patch(
                "serving.servers.bootstrap._bootstrap_routewise_from_logs",
                new=AsyncMock(),
            ),
            patch("serving.servers.bootstrap.logger") as mock_logger,
            pytest.raises(EnvelopeNotCalibratedError, match="uncalibrated"),
        ):
            await bootstrap.initialize()

        registry.runtime_override_for_router.assert_called_once_with(managed_router)
        mock_logger.error.assert_called_once_with(
            "Runtime RouteWise override failed envelope calibration for "
            "model=%s; refusing unsafe fallback to strategy=%s",
            "m",
            "fixed",
        )


class TestBootstrapShutdown:
    """Test bootstrap shutdown functionality."""

    @pytest.mark.asyncio
    async def test_shutdown_cleans_up_resources(self, app_services):
        """Test that shutdown properly cleans up all resources."""
        # Mock cleanup methods
        app_services.db_pools.cleanup = AsyncMock()

        # Add routing manager with health monitor
        routing_manager = MagicMock()
        routing_manager.shutdown = AsyncMock()
        app_services.routing_manager = routing_manager

        await bootstrap.shutdown(app_services)

        # Verify cleanup was called
        app_services.db_pools.cleanup.assert_called_once()
        routing_manager.shutdown.assert_called_once()

    @pytest.mark.asyncio
    async def test_shutdown_handles_exceptions(self, app_services):
        """Test that shutdown continues even if cleanup fails."""
        # Make cleanup raise an exception
        app_services.db_pools.cleanup = AsyncMock(side_effect=Exception("DB cleanup failed"))

        # Should not raise, but should log the error
        with patch("serving.servers.bootstrap.logger") as mock_logger:
            await bootstrap.shutdown(app_services)

            # Check that error was logged
            mock_logger.error.assert_called()


class TestBootstrapHelpers:
    """Test bootstrap helper functions."""

    def test_init_db_pools_disabled(self, monkeypatch):
        """No pools are built when the database is disabled."""
        monkeypatch.setenv("DB_ENABLED", "false")

        assert bootstrap._init_db_pools() is None

    @pytest.mark.asyncio
    async def test_init_router_with_gemini(self, monkeypatch, tmp_path):
        """Gemini should be loaded from YAML, not env fallback."""
        models_yaml = tmp_path / "models_gemini.yaml"
        models_yaml.write_text(
            """
models:
  - id: gemini-2.5-flash
    name: Gemini 2.5 Flash
    provider: gemini
    provider_model_id: "gemini-2.5-flash"
    base_url: https://generativelanguage.googleapis.com/v1beta
    api_key: test-key
    context_length: 1048576
    max_output_length: 8192
    supports_tools: true
    supports_structured_output: true
    supported_params: [temperature, top_p, top_k, max_tokens, stop]
    route:
      - kind: gemini
        weight: 1.0
        base_url: https://generativelanguage.googleapis.com/v1beta
        api_key: test-key
        provider_model_id: "gemini-2.5-flash"
"""
        )
        seed_models(monkeypatch, models_yaml)

        router = FixedRouter()
        await bootstrap._init_router_and_models(router)
        assert "gemini-2.5-flash" in router.routes


class TestBootstrapErrorHandling:
    """Test error handling in bootstrap."""

    @pytest.mark.asyncio
    async def test_initialize_continues_without_a_model_catalog(self, mock_env):
        """Test that initialize continues, with a warning, when no catalog is configured."""
        with (
            patch("serving.servers.bootstrap._init_db_pools", return_value=None),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch("serving.servers.bootstrap.logger") as mock_logger,
        ):
            services = await bootstrap.initialize()

            # Should still return services
            assert isinstance(services, AppServices)
            # Should log a warning about the missing catalog
            mock_logger.warning.assert_called()


class _RouteAdapter(BaseAdapter):
    """Adapter double for a route-table test; it is never sent a request."""

    def __init__(self, endpoint_id: str) -> None:
        super().__init__(
            ModelConfig(
                id="m",
                name="m",
                provider=endpoint_id.split(":")[1],
                base_url="https://upstream.example/v1",
                endpoint_id=endpoint_id,
            )
        )

    async def chat_completion(self, messages, **params):
        raise NotImplementedError

    async def stream_chat_completion(self, messages, **params):
        raise NotImplementedError
        yield


@pytest.mark.asyncio
async def test_initialize_keeps_route_states_when_their_first_load_fails(mock_env):
    """One failed read at boot must not turn disabled and deleted routes on until a restart.

    The resolver is attached anyway, as the offload resolver is; its refresh loop
    retries the read and, once it lands, takes deleted config routes out of the
    route table, which boot could not do without the states.
    """
    db_pools = _mock_db_pools()
    store = MagicMock()
    store.get_setting = AsyncMock(return_value=None)
    store.list_all_provider_route_states = AsyncMock(
        side_effect=ConnectionError("database unavailable")
    )
    for name in (
        "list_all_provider_route_candidates",
        "list_all_provider_route_configs",
        "list_all_route_capability_overrides",
        "list_settings",
    ):
        setattr(store, name, AsyncMock(return_value=[]))

    async def _register_boot_catalog(router, **_kwargs):
        router.register_route(
            "m", [(_RouteAdapter("m:first-api"), 1.0), (_RouteAdapter("m:deleted-api"), 1.0)]
        )
        return {}, [ModelRegistrationInfo(model_id="m")]

    with (
        patch("serving.servers.bootstrap._init_db_pools", return_value=db_pools),
        patch(
            "serving.servers.bootstrap._init_router_and_models",
            new=_register_boot_catalog,
        ),
        patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
        patch("serving.servers.bootstrap.PostgresOperationalStore", return_value=AsyncMock()),
        patch("serving.servers.bootstrap.CachedOperationalStore", return_value=store),
        patch("serving.servers.bootstrap.ResponseStore", return_value=AsyncMock()),
        patch("serving.servers.bootstrap.BatchStore", return_value=AsyncMock()),
    ):
        services = await bootstrap.initialize()
        for _ in range(10):
            await asyncio.sleep(0)

    resolver = services.route_state_resolver
    assert resolver is not None
    assert services.router.route_state_resolver is resolver
    # Writes wait for a snapshot they can trust; routing reads the empty one.
    assert resolver.ready is False
    assert services.routing_sync is not None
    assert services.routing_sync.late_route_removals is not None

    # The read recovers: RoutingSynchronizer housekeeping reloads states and runs removals.
    # The pool of this boot is a stub, so the routes are read from a store with rows.
    with_empty_routing_reads(store)
    app_config.attach(RoutingConfigStore(store, catalog_models=["m"]))
    deleted = {"model_id": "m", "route_id": "m:deleted-api", "disabled": False, "removed": True}
    store.list_all_provider_route_states = AsyncMock(return_value=[deleted])
    store.list_provider_route_states_for_model = AsyncMock(return_value=[deleted])
    await services.routing_sync._run_periodic_housekeeping(changed=False)
    assert resolver.ready is True
    assert services.routing_sync.late_route_removals is None

    assert services.router.routes == {}
    live_bundle = services.live_routing_table.resolve("m")
    assert live_bundle is not None
    assert [entry[2] for entry in live_bundle.route.raw_adapters] == ["m:first-api"]
    assert [
        ep.endpoint_id
        for ep in services.routing_reconciler.readonly_snapshot().models["m"].endpoints
    ] == ["m:first-api"]
    await bootstrap.shutdown(services)


@pytest.mark.parametrize(
    ("read", "attr", "rows"),
    [
        (
            "list_disabled_providers",
            "disabled_provider_resolver",
            [{"provider": "zai"}],
        ),
        (
            "list_all_weight_overrides",
            "weight_override_resolver",
            [{"model_id": "m", "endpoint_id": "m:zai-api", "weight": 0.0}],
        ),
    ],
)
async def test_initialize_keeps_admin_routing_choices_when_their_first_load_fails(
    mock_env, read, attr, rows
):
    """The router consults them once a retry succeeds, not only after a restart."""
    with _database_boot(AsyncMock()) as (_pool, _store_class):
        store = bootstrap.CachedOperationalStore()
        for name in (
            "list_disabled_providers",
            "list_all_weight_overrides",
            "list_all_provider_route_states",
            "list_all_provider_route_candidates",
            "list_all_provider_route_configs",
            "list_all_route_capability_overrides",
            "list_settings",
        ):
            setattr(store, name, AsyncMock(return_value=[]))
        setattr(store, read, AsyncMock(side_effect=ConnectionError("database unavailable")))
        services = await bootstrap.initialize()

    try:
        resolver = getattr(services, attr)
        assert resolver is not None
        assert getattr(services.router, attr) is resolver
        setattr(store, read, AsyncMock(return_value=rows))
        await reload_effective_route_resolvers(services)
        if attr == "disabled_provider_resolver":
            assert resolver.is_disabled("zai") is True
        else:
            assert resolver.get_snapshot_for_model("m") == {"m:zai-api": 0.0}
    finally:
        await bootstrap.shutdown(services)


async def test_initialize_keeps_the_models_whose_routes_it_could_not_build(mock_env):
    """The routing refresh retries them, and it reads the final services."""

    async def one_route_failed(self, **_kwargs):
        self.services.routing_retry_models.add("unresolved-host")
        return {"unresolved-host"}

    with (
        _database_boot(AsyncMock()),
        patch(
            "serving.routing_runtime.reconciler.RoutingReconciler.reconcile_all",
            new=one_route_failed,
        ),
        patch("serving.config.routing_sync.RoutingSynchronizer") as synchronizer,
    ):
        synchronizer.return_value.start = AsyncMock()
        synchronizer.return_value.stop = AsyncMock()
        services = await bootstrap.initialize()

    try:
        assert services.routing_retry_models == {"unresolved-host"}
    finally:
        await bootstrap.shutdown(services)


# --- Batch inference wiring ---------------------------------------------------


@contextmanager
def _database_boot(batch_store):
    """Stub a database-backed initialize() whose batch store is ``batch_store``.

    The cached operational store is a ``MagicMock`` whose async ``get_setting``
    returns ``None``, the absent-policy state startup's accounting-policy load
    reads as legacy USD. Yields the pool and the ``BatchStore`` class double.
    """
    db_pools = _mock_db_pools()
    # Startup loads the accounting policy through the operational store's async
    # ``get_setting``; a bare MagicMock would make that await raise TypeError.
    # ``None`` is the absent-policy state: legacy USD with an identity rate.
    cached_store = MagicMock()
    cached_store.get_setting = AsyncMock(return_value=None)
    with (
        patch("serving.servers.bootstrap._init_db_pools", return_value=db_pools),
        patch(
            "serving.servers.bootstrap._init_router_and_models",
            new=AsyncMock(return_value=({}, [])),
        ),
        patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
        patch("serving.servers.bootstrap.PostgresOperationalStore", return_value=AsyncMock()),
        patch("serving.servers.bootstrap.CachedOperationalStore", return_value=cached_store),
        patch("serving.servers.bootstrap.ResponseStore", return_value=AsyncMock()),
        patch("serving.servers.bootstrap.email_scheduler.start_scheduler"),
        patch(
            "serving.servers.bootstrap.email_scheduler.rehydrate_scheduled_broadcasts",
            new=AsyncMock(),
        ),
        patch("serving.servers.bootstrap.email_scheduler.get_scheduler", return_value=None),
        patch("serving.servers.bootstrap.BatchStore", return_value=batch_store) as store_class,
    ):
        yield db_pools.pool, store_class


@pytest.mark.asyncio
async def test_initialize_builds_the_batch_store_beside_the_responses_store(mock_env):
    """A database brings the batch store and the caps cache in front of it."""
    from serving.batch.model_limits import BatchModelLimits

    batch_store = AsyncMock()

    with _database_boot(batch_store) as (pool, batch_store_class):
        services = await bootstrap.initialize()

    batch_store_class.assert_called_once_with(pool)
    assert services.batch_store is batch_store
    assert isinstance(services.batch_model_limits, BatchModelLimits)
    assert services.batch_model_limits._store is batch_store
    # The worker starts from the app lifespan, not from initialize().
    assert services.batch_scheduler is None


@pytest.fixture
def batch_scheduler_class():
    """Stand in for ``serving.batch.scheduler.BatchScheduler``, recording each worker built."""

    class FakeBatchScheduler:
        instances: list = []  # noqa: RUF012

        def __init__(self, *, app, services, store, limits, **options):
            self.options = options
            self.app = app
            self.services = services
            self.store = store
            self.limits = limits
            self.started = 0
            self.stop = AsyncMock()
            type(self).instances.append(self)

        def start(self):
            self.started += 1

        def notify(self):
            pass

    module = SimpleNamespace(BatchScheduler=FakeBatchScheduler)
    with patch.dict(sys.modules, {"serving.batch.scheduler": module}):
        yield FakeBatchScheduler


def test_the_batch_scheduler_starts_with_the_store_and_its_caps(batch_scheduler_class):
    app = object()
    store = MagicMock()
    limits = MagicMock()
    services = AppServices(router=FixedRouter(), batch_store=store, batch_model_limits=limits)

    bootstrap.start_batch_scheduler(app, services)
    bootstrap.start_batch_scheduler(app, services)

    (scheduler,) = batch_scheduler_class.instances
    assert scheduler.app is app
    assert scheduler.services is services
    assert scheduler.store is store
    assert scheduler.limits is limits
    assert scheduler.started == 1
    assert services.batch_scheduler is scheduler


def test_a_batch_scheduler_that_fails_to_start_leaves_the_gateway_up(batch_scheduler_class):
    def broken_start(self):
        raise RuntimeError("boom")

    batch_scheduler_class.start = broken_start
    services = AppServices(router=FixedRouter(), batch_store=MagicMock())

    with patch("serving.servers.bootstrap.logger") as mock_logger:
        bootstrap.start_batch_scheduler(object(), services)

    assert services.batch_scheduler is None
    mock_logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_shutdown_carries_on_when_the_batch_scheduler_fails_to_stop():
    scheduler = MagicMock()
    scheduler.stop = AsyncMock(side_effect=RuntimeError("stuck"))
    db_pools = MagicMock()
    db_pools.cleanup = AsyncMock()
    services = AppServices(router=FixedRouter(), db_pools=db_pools, batch_scheduler=scheduler)

    with patch("serving.servers.bootstrap.logger") as mock_logger:
        await bootstrap.shutdown(services)

    mock_logger.exception.assert_any_call("Batch scheduler shutdown failed")
    db_pools.cleanup.assert_awaited_once()


@pytest.mark.asyncio
async def test_without_their_resolver_or_results_store_experiments_do_not_start():
    from tests.fixtures.experiments import FakeResolver, FakeResultStore

    for resolver, store in ((None, FakeResultStore()), (FakeResolver(), None)):
        services = AppServices(
            router=FixedRouter(),
            db_pools=MagicMock(),
            experiment_resolver=resolver,
            experiment_store=store,
        )
        await bootstrap._start_experiments(services)
        assert services.experiment_runner is None


@pytest.mark.asyncio
async def test_experiments_that_fail_to_start_leave_the_gateway_up(monkeypatch):
    from serving.experiments import runner
    from serving.servers.routers.completions_logging import CompletionsLogger
    from tests.fixtures.experiments import FakeResolver, FakeResultStore

    monkeypatch.setattr(runner.ExperimentRunner, "start", AsyncMock(side_effect=RuntimeError("no")))
    logger = CompletionsLogger(log_store=None)
    services = AppServices(
        router=FixedRouter(),
        db_pools=MagicMock(),
        completions_logger=logger,
        experiment_resolver=FakeResolver(),
        experiment_store=FakeResultStore(),
    )
    await bootstrap._start_experiments(services)
    assert services.experiment_runner is None
    assert logger._log_observer is None


@pytest.mark.asyncio
async def test_shutdown_stops_experiments_after_the_batch_scheduler_and_before_the_stores():
    order: list[str] = []
    scheduler = MagicMock()
    scheduler.stop = AsyncMock(side_effect=lambda: order.append("batch scheduler"))
    runner = MagicMock()
    runner.stop = AsyncMock(side_effect=lambda: order.append("experiments"))
    log_store = MagicMock()
    log_store.cleanup = AsyncMock(side_effect=lambda: order.append("log store"))
    db_pools = MagicMock()
    db_pools.cleanup = AsyncMock(side_effect=lambda: order.append("database pools"))
    services = AppServices(
        router=FixedRouter(),
        db_pools=db_pools,
        log_store=log_store,
        batch_scheduler=scheduler,
        experiment_runner=runner,
    )

    await bootstrap.shutdown(services)

    runner.stop.assert_awaited_once()
    assert order[:2] == ["batch scheduler", "experiments"]
    assert services.experiment_runner is None


@pytest.mark.asyncio
async def test_shutdown_ends_every_refresh_before_the_pools_close():
    """Closing a pool waits for the refresh that holds one of its connections."""
    names = [f.name for f in dataclasses.fields(AppServices) if f.name.endswith("_refresh_task")]
    assert {"lab_machine_refresh_task", "batch_route_refresh_task"} <= set(names)
    reading = asyncio.Event()

    async def refresh() -> None:
        await reading.wait()

    tasks = {name: asyncio.create_task(refresh()) for name in names}
    running_at_close: list[str] = []
    db_pools = MagicMock()
    db_pools.cleanup = AsyncMock(
        side_effect=lambda: running_at_close.extend(n for n, t in tasks.items() if not t.done())
    )

    await bootstrap.shutdown(AppServices(router=FixedRouter(), db_pools=db_pools, **tasks))

    db_pools.cleanup.assert_awaited_once()
    assert running_at_close == []


@pytest.mark.asyncio
async def test_shutdown_ends_startup_work_before_the_pools_close():
    """A backfill or index build still running at stop may hold a connection for hours."""
    building = bootstrap._spawn_background_task(asyncio.Event().wait())
    ended_at_close: list[bool] = []
    db_pools = MagicMock()
    db_pools.cleanup = AsyncMock(side_effect=lambda: ended_at_close.append(building.done()))

    await bootstrap.shutdown(AppServices(router=FixedRouter(), db_pools=db_pools))

    assert ended_at_close == [True]
    assert building.cancelled()


@pytest.mark.asyncio
async def test_shutdown_carries_on_when_experiments_fail_to_stop():
    runner = MagicMock()
    runner.stop = AsyncMock(side_effect=RuntimeError("stuck"))
    db_pools = MagicMock()
    db_pools.cleanup = AsyncMock()
    services = AppServices(router=FixedRouter(), db_pools=db_pools, experiment_runner=runner)

    with patch("serving.servers.bootstrap.logger") as mock_logger:
        await bootstrap.shutdown(services)

    mock_logger.exception.assert_any_call("Experiments shutdown failed")
    db_pools.cleanup.assert_awaited_once()
    assert services.experiment_runner is None


@pytest.mark.asyncio
async def test_the_lifespan_starts_the_batch_scheduler_once_services_are_set(monkeypatch):
    from fastapi import FastAPI

    from serving.servers import app as app_module

    services = AppServices(router=FixedRouter())
    started: list[tuple] = []

    async def initialize():
        return services

    def start_batch_scheduler(app, received):
        assert app.state.services is received
        started.append((app, received))

    monkeypatch.setattr(app_module.bootstrap, "initialize", initialize)
    monkeypatch.setattr(app_module.bootstrap, "shutdown", AsyncMock())
    monkeypatch.setattr(app_module.bootstrap, "start_batch_scheduler", start_batch_scheduler)
    monkeypatch.setenv("ADMIN_TOKEN", "configured")
    app = FastAPI()

    async with app_module.lifespan(app):
        assert started == [(app, services)]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_lifespan_loads_the_token_encoding_in_the_background(monkeypatch, fails):
    """Started before anything can estimate tokens, and stopped last, or when startup fails."""
    from fastapi import FastAPI

    from serving.servers import app as app_module

    order: list[str] = []

    async def initialize():
        order.append("initialize")
        if fails:
            raise RuntimeError("no database")
        return AppServices(router=FixedRouter())

    async def shutdown(_services):
        order.append("shutdown")

    monkeypatch.setattr(app_module, "start_encoding_loader", lambda: order.append("start"))
    monkeypatch.setattr(app_module, "stop_encoding_loader", lambda: order.append("stop"))
    monkeypatch.setattr(app_module.bootstrap, "initialize", initialize)
    monkeypatch.setattr(app_module.bootstrap, "shutdown", shutdown)
    monkeypatch.setattr(app_module.bootstrap, "start_batch_scheduler", MagicMock())

    with pytest.raises(RuntimeError) if fails else contextlib.nullcontext():
        async with app_module.lifespan(FastAPI()):
            order.append("serving")

    if fails:
        assert order == ["start", "initialize", "stop"]
    else:
        assert order == ["start", "initialize", "serving", "shutdown", "stop"]


@pytest.mark.asyncio
async def test_fresh_cny_boot_binds_before_schedulers_and_capability_snapshot(
    mock_env, monkeypatch
):
    """Fresh-process USD defaults cannot leak into a CNY instance registration."""
    import json
    from decimal import Decimal

    from serving.accounting import AccountingPolicy, bind_accounting_policy, get_accounting_policy
    from serving.config.distribution import DistributionConfig
    from serving.shared_spend import mode

    policy = AccountingPolicy("CNY", Decimal("6.7180"), "2026-11-05", "synthetic rate")
    bind_accounting_policy(None)
    assert get_accounting_policy().currency == "USD"
    store = MagicMock()
    store.get_setting = AsyncMock(
        side_effect=lambda key: (
            {"value": json.dumps(policy.as_dict()), "value_type": "json"}
            if key in {"accounting:policy", "accounting:migration"}
            else None
        )
    )
    observed = []
    with (
        _provider_stats_startup(
            scheduler=None, backfill_missing=AsyncMock(), backfill_token_columns=AsyncMock()
        ),
        monkeypatch.context() as scoped,
    ):
        scoped.setattr(bootstrap, "CachedOperationalStore", lambda *_: store)
        scoped.setattr(
            "serving.config.distribution.get_active_distribution_config",
            lambda: DistributionConfig(
                schema_version=1, distribution={"id": "synthetic"}, accounting={"currency": "CNY"}
            ),
        )
        scoped.setattr(
            bootstrap.email_scheduler,
            "start_scheduler",
            lambda _: observed.append(("scheduler", mode.capability())),
        )
        scoped.setattr(
            bootstrap,
            "_start_live_config",
            lambda _: observed.append(("reporter", mode.capability())),
        )
        services = await bootstrap.initialize()
        try:
            assert [kind for kind, _ in observed] == ["scheduler", "reporter"]
            assert all(
                cap["currency"] == "CNY" and cap["usd_to_currency_rate"] == "6.7180"
                for _, cap in observed
            )
        finally:
            await bootstrap.shutdown(services)
            bind_accounting_policy(None)
