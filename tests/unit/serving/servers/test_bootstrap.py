"""Tests for bootstrap module."""

import asyncio
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Add project root to Python path
project_root = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(project_root))

from pathlib import Path

import pytest

from routing.manager import RoutingManager
from routing.routers import FixedRouter
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.config.model_visibility import ModelVisibilityResolver
from serving.servers import bootstrap
from serving.servers.deps import AppServices
from serving.servers.registry import ModelRegistrationInfo
from tests.fixtures.application_documents import seed_models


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


def _mock_routewise(*, config: RouteWiseConfig | None = None) -> MagicMock:
    """Return a strict RouteWise double with production-shaped configuration."""
    router = MagicMock(spec=RouteWiseRouter)
    router.config = config or RouteWiseConfig()
    return router


@contextmanager
def _provider_stats_startup(*, scheduler, backfill_missing, backfill_token_columns):
    """Stub a database-backed initialize() around its provider-stats backfill.

    The stores and the email scheduler are doubles, ``scheduler`` is what
    ``get_scheduler()`` reports, and the two backfills are replaced. Yields
    the pool the backfills should be handed.
    """
    db_logger = AsyncMock()
    db_logger.pool = object()
    cached_store = MagicMock()
    cached_store.get_setting = AsyncMock(return_value=None)
    with (
        patch("serving.servers.bootstrap._init_db_logger", return_value=db_logger),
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
        yield db_logger.pool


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

        logger = AsyncMock()
        check = AsyncMock(side_effect=AccountingSchemaUnavailable("native columns missing"))
        monkeypatch.setattr(bootstrap, "require_accounting_schema", check)
        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=logger),
            patch("serving.servers.bootstrap._init_router_and_models", new=AsyncMock()) as models,
            pytest.raises(AccountingSchemaUnavailable, match="native columns missing"),
        ):
            await bootstrap.initialize()
        logger.initialize.assert_awaited_once()
        check.assert_awaited_once_with(logger.pool)
        logger.cleanup.assert_awaited_once()
        models.assert_not_awaited()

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
                refresh_probe_task=True,
            )

        assert [call.args[2] for call in apply_settings.await_args_list] == [
            "model-a",
            "model-b",
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("changed", [False, True])
    async def test_reload_effective_route_state_rebuilds_only_on_change(
        self,
        monkeypatch,
        changed,
    ):
        resolver = SimpleNamespace(load_all=AsyncMock(return_value=changed))
        registry = MagicMock()
        rebuild = MagicMock()
        refresh_state = bootstrap._EffectiveRouteRefreshState()
        monkeypatch.setattr(bootstrap, "rebuild_cached_routewise_routers", rebuild)

        result = await bootstrap._reload_effective_route_state(
            resolver,
            registry,
            refresh_state,
        )

        assert result is changed
        resolver.load_all.assert_awaited_once_with()
        if changed:
            rebuild.assert_called_once_with(registry)
        else:
            rebuild.assert_not_called()

    @pytest.mark.asyncio
    async def test_reload_effective_route_state_retries_failed_rebuild(self, monkeypatch):
        resolver = SimpleNamespace(load_all=AsyncMock(side_effect=[True, False]))
        registry = MagicMock()
        rebuild = MagicMock(side_effect=[RuntimeError("rebuild failed"), None])
        refresh_state = bootstrap._EffectiveRouteRefreshState()
        monkeypatch.setattr(bootstrap, "rebuild_cached_routewise_routers", rebuild)

        with pytest.raises(RuntimeError, match="rebuild failed"):
            await bootstrap._reload_effective_route_state(
                resolver,
                registry,
                refresh_state,
            )

        assert refresh_state.rebuild_pending is True
        assert (
            await bootstrap._reload_effective_route_state(
                resolver,
                registry,
                refresh_state,
            )
            is True
        )
        assert refresh_state.rebuild_pending is False
        assert rebuild.call_count == 2

    @pytest.mark.asyncio
    async def test_initialize_returns_app_services(self, mock_env):
        """Test that initialize returns properly typed AppServices."""
        from routing.model_router_registry import ModelRouterRegistry

        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [])),
            ),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch(
                "serving.servers.bootstrap.ModelRouterRegistry",
                wraps=ModelRouterRegistry,
            ) as registry_factory,
        ):
            services = await bootstrap.initialize()

            assert isinstance(services, AppServices)
            assert isinstance(services.router, FixedRouter)
            assert services.db_logger is None  # Disabled in mock_env
            assert services.routing_manager is None
            assert services.model_visibility_resolver is None
            assert services.model_router_registry is not None
            assert (
                services.model_router_registry._dependencies.health_registry
                is services.router._health_registry
            )
            assert registry_factory.call_args.kwargs["shared_fixed_router"] is services.router
            assert services.model_router_registry._shared_fixed is services.router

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
            patch("serving.servers.bootstrap.DatabaseLogger") as MockDBLogger,
            patch("serving.servers.bootstrap.PostgresOperationalStore") as MockPGOp,
            patch("serving.servers.bootstrap.ResponseStore", return_value=AsyncMock()),
            patch("serving.servers.bootstrap.BatchStore", return_value=AsyncMock()),
        ):
            mock_logger = AsyncMock()
            MockDBLogger.return_value = mock_logger

            mock_pg_op = AsyncMock()
            mock_pg_op.get_setting.return_value = None
            MockPGOp.return_value = mock_pg_op

            services = await bootstrap.initialize()

            assert services.db_logger is not None
            mock_logger.initialize.assert_called_once()
            mock_pg_op.initialize.assert_called_once()
            assert isinstance(services.model_visibility_resolver, ModelVisibilityResolver)

    @pytest.mark.asyncio
    async def test_initialize_attaches_model_visibility_resolver_when_operational_store_exists(
        self, mock_env
    ):
        """Operational store-backed boot should expose a model visibility resolver."""
        mock_db_logger = AsyncMock()
        mock_db_logger.pool = object()

        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=mock_db_logger),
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
            assert isinstance(services.model_visibility_resolver, ModelVisibilityResolver)
            assert services.model_visibility_resolver._store is cached_store

    @pytest.mark.asyncio
    async def test_initialize_logs_warning_when_model_visibility_resolver_init_fails(
        self, mock_env
    ):
        """Resolver initialization failures should be non-fatal."""
        mock_db_logger = AsyncMock()
        mock_db_logger.pool = object()

        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=mock_db_logger),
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
    async def test_initialize_survives_failing_provider_stats_backfill(self, mock_env):
        """A failing backfill step is logged; the next step and startup go on."""
        backfill_missing = AsyncMock(side_effect=RuntimeError("seed failed"))
        backfill_token_columns = AsyncMock(side_effect=RuntimeError("fill failed"))

        with (
            _provider_stats_startup(
                scheduler=MagicMock(),
                backfill_missing=backfill_missing,
                backfill_token_columns=backfill_token_columns,
            ),
            patch("serving.servers.bootstrap.logger") as mock_logger,
        ):
            services = await bootstrap.initialize()
            await _until_awaited(backfill_token_columns)

        assert isinstance(services, AppServices)
        backfill_token_columns.assert_awaited_once()
        mock_logger.warning.assert_any_call(
            "provider-stats backfill failed (non-fatal): seed failed"
        )
        mock_logger.warning.assert_any_call(
            "provider-stats token backfill failed (non-fatal): fill failed"
        )

    @pytest.mark.asyncio
    async def test_initialize_loads_models_yaml(self, mock_env, temp_models_yaml, monkeypatch):
        """Test that models.yaml is loaded and registered."""
        seed_models(monkeypatch, Path(temp_models_yaml))
        monkeypatch.setenv("LOCAL_DEPLOYMENT_URL", "http://localhost:8001")

        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
        ):
            services = await bootstrap.initialize()

            # Check that routes were registered
            assert len(services.router.routes) > 0
            assert "test-model-1" in services.router.routes
            assert "test-alias-1" in services.router.routes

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
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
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
    async def test_nimbus_only_manages_cloud_routewise_through_its_owner(
        self, mock_env, monkeypatch
    ):
        catalog = {
            "models": [
                {
                    "id": "model-a",
                    "provider": "sglang",
                    "router": "nimbus",
                    "aliases": ["alias-a"],
                    "router_params": {
                        "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0},
                        "routewise": {"envelope_bootstrap_donor_models": ["donor"]},
                    },
                    "route": [
                        {
                            "kind": "sglang",
                            "base_url": "https://admission.example/v1",
                            "deployment_type": "self_hosted",
                            "admission": "nimbus",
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
            patch.object(bootstrap, "_init_db_logger", return_value=None),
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
                assert isinstance(inner, RouteWiseRouter)
                assert services.managed_routers == [owner]
                assert inner._health_registry is services.router._health_registry
                assert logs.await_args.args[1:] == (
                    [inner],
                    {id(inner): {"model-a", "alias-a"}},
                    {id(inner): {"donor": "model-a"}},
                )
                assert probes.await_args.args[1:] == ([inner], {id(inner): {"model-a", "alias-a"}})
                bootstrap._collect_routewise_runtime_routers(
                    registry, {"model-a"}, services.managed_routers
                )
                assert services.managed_routers == [owner]
                start.assert_awaited_once()
            finally:
                await bootstrap.shutdown(services)
            stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_initialize_constructs_user_concurrency_limiter(self, mock_env):
        """services.user_concurrency_limiter must be a UserConcurrencyLimiter
        with caps for free/pro/internal/admin."""
        from serving.servers.concurrency import UNLIMITED_CONCURRENCY, UserConcurrencyLimiter

        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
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
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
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
        registry_instance.get_router = MagicMock(return_value=mock_routewise)
        registry_instance.get_router_name.return_value = "routewise"
        registry_instance.managed_routers.return_value = []
        registry_instance.runtime_override_for_router.return_value = None

        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [info])),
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
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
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

        mock_db_logger = AsyncMock()
        mock_db_logger.pool = object()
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

        async def record_provider_route_config_restore(*_args):
            events.append("configs")

        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=mock_db_logger),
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
                "serving.servers.routers.admin.provider_routes."
                "apply_persisted_model_router_strategy_overrides",
                new=AsyncMock(),
            ),
            patch(
                "serving.servers.routers.admin.provider_routes."
                "apply_persisted_provider_route_candidates",
                new=AsyncMock(return_value={"runtime-m"}),
            ),
            patch(
                "serving.servers.routers.admin.provider_routes."
                "apply_persisted_provider_route_configs",
                new=AsyncMock(side_effect=record_provider_route_config_restore),
            ),
            patch(
                "serving.servers.bootstrap._bootstrap_routewise_from_logs",
                new=AsyncMock(side_effect=record_routewise_bootstrap),
            ) as bootstrap_logs,
        ):
            services = await bootstrap.initialize()

        assert services.managed_routers == [runtime_routewise]
        assert events == ["configs", "bootstrap:runtime-m", "settings", "start"]
        assert bootstrap_logs.await_count == 1
        runtime_call = bootstrap_logs.await_args_list[0]
        assert runtime_call.args[0] is log_store
        assert runtime_call.args[1] == [runtime_routewise]
        assert runtime_call.args[2] == {id(runtime_routewise): {"runtime-m"}}
        runtime_routewise.attach_operational_store.assert_called_once_with(cached_store)
        runtime_routewise.bootstrap_from_probe_rows.assert_called_once_with([])
        runtime_routewise.set_probe_sample_watermark.assert_called_once_with(0)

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
    async def test_routewise_db_bootstrap_includes_envelope_donor_models(self):
        """Donor model ids widen the envelope query and map onto the target."""
        log_store = AsyncMock()
        log_store.get_routewise_bootstrap_rows.side_effect = [
            [{"model_id": "m", "source": "latency"}],
            [{"model_id": "donor", "source": "envelope"}],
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
            "latency_events": 0,
            "failed_attempts": 0,
            "envelope_samples": 1,
        }

        await bootstrap._bootstrap_routewise_from_logs(
            log_store,
            [rw],
            {id(rw): {"m"}},
            {id(rw): {"donor": "m", "Donor-Alias": "m"}},
        )

        latency_call = log_store.get_routewise_bootstrap_rows.await_args_list[0].kwargs
        envelope_call = log_store.get_routewise_bootstrap_rows.await_args_list[1].kwargs
        # Latency stays own-model; envelope query includes donors + aliases.
        assert latency_call["model_ids"] == ["m"]
        assert envelope_call["model_ids"] == ["Donor-Alias", "donor", "m"]
        rw.bootstrap_from_log_rows.assert_any_call(
            [{"model_id": "donor", "source": "envelope"}],
            include_latency=False,
            include_envelope=True,
            envelope_model_overrides={"donor": "m", "Donor-Alias": "m"},
        )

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
        registry_instance.get_router = MagicMock(return_value=mock_routewise)
        registry_instance.get_router_name.return_value = "routewise"
        registry_instance.managed_routers.return_value = []
        registry_instance.runtime_override_for_router.return_value = None

        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [info])),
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
        registry.get_router = MagicMock(return_value=managed_router)
        registry.get_router_name.return_value = "routewise"
        registry.managed_routers.return_value = []
        registry.runtime_override_for_router.return_value = override

        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [info])),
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
        registry.prepare_router_strategy_change.assert_not_called()
        registry.commit_router_strategy_change.assert_not_called()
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
        app_services.db_logger.cleanup = AsyncMock()

        # Add routing manager with health monitor
        routing_manager = MagicMock()
        routing_manager.shutdown = AsyncMock()
        app_services.routing_manager = routing_manager

        await bootstrap.shutdown(app_services)

        # Verify cleanup was called
        app_services.db_logger.cleanup.assert_called_once()
        routing_manager.shutdown.assert_called_once()

    @pytest.mark.asyncio
    async def test_shutdown_handles_none_services(self):
        """Test that shutdown handles None values gracefully."""
        services = AppServices(router=FixedRouter(), db_logger=None, routing_manager=None)

        # Should not raise any errors
        await bootstrap.shutdown(services)

    @pytest.mark.asyncio
    async def test_shutdown_handles_exceptions(self, app_services):
        """Test that shutdown continues even if cleanup fails."""
        # Make cleanup raise an exception
        app_services.db_logger.cleanup = AsyncMock(side_effect=Exception("DB cleanup failed"))

        # Should not raise, but should log the error
        with patch("serving.servers.bootstrap.logger") as mock_logger:
            await bootstrap.shutdown(app_services)

            # Check that error was logged
            mock_logger.error.assert_called()


class TestBootstrapHelpers:
    """Test bootstrap helper functions."""

    def test_init_db_logger_postgres(self, monkeypatch):
        """Test PostgreSQL database logger initialization."""
        monkeypatch.setenv("DB_HOST", "testhost")
        monkeypatch.setenv("DB_PORT", "5433")
        monkeypatch.setenv("DB_NAME", "testdb")
        monkeypatch.setenv("DB_USER", "testuser")
        monkeypatch.setenv("DB_PASSWORD", "testpass")

        # Clear settings cache to pick up new environment variables
        from serving.config.settings import get_settings

        get_settings.cache_clear()

        logger = bootstrap._init_db_logger()

        assert logger is not None
        assert isinstance(logger, bootstrap.DatabaseLogger)
        assert logger.db_config["host"] == "testhost"
        assert logger.db_config["port"] == 5433
        assert logger.db_config["database"] == "testdb"
        assert logger.db_config["user"] == "testuser"
        assert logger.db_config["password"] == "testpass"

    def test_init_db_logger_disabled(self, monkeypatch):
        """Test database logger when disabled."""
        monkeypatch.setenv("DB_ENABLED", "false")

        logger = bootstrap._init_db_logger()

        assert logger is None

    @pytest.mark.asyncio
    async def test_init_router_with_remote_models(self, monkeypatch, tmp_path):
        """Router should register purely remote models from YAML."""
        models_yaml = tmp_path / "remote_models.yaml"
        models_yaml.write_text(
            """
models:
  - id: remote-model
    name: Remote Only Model
    provider: zai
    context_length: 8192
    max_output_length: 4096
    route:
      - kind: zai
        weight: 1.0
        base_url: https://api.example.com
        api_key: test-key
"""
        )

        seed_models(monkeypatch, models_yaml)

        router = FixedRouter()

        await bootstrap._init_router_and_models(router)

        assert "remote-model" in router.routes
        assert len(router.routes["remote-model"].adapters) == 1

    @pytest.mark.asyncio
    async def test_init_router_with_deepseek(self, monkeypatch, tmp_path):
        """DeepSeek should be loaded from YAML, not env fallback."""
        models_yaml = tmp_path / "models_deepseek.yaml"
        models_yaml.write_text(
            """
models:
  - id: deepseek-chat
    name: DeepSeek Chat
    provider: deepseek
    base_url: https://api.deepseek.com/v1
    api_key: test-key
    context_length: 65536
    max_output_length: 8192
    supports_tools: true
    supports_structured_output: true
    supported_params: [temperature, top_p, max_tokens, stop, frequency_penalty, presence_penalty]
    route:
      - kind: deepseek
        weight: 1.0
        base_url: https://api.deepseek.com/v1
        api_key: test-key
"""
        )
        seed_models(monkeypatch, models_yaml)

        router = FixedRouter()
        await bootstrap._init_router_and_models(router)
        assert "deepseek-chat" in router.routes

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
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
            patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
            patch("serving.servers.bootstrap.logger") as mock_logger,
        ):
            services = await bootstrap.initialize()

            # Should still return services
            assert isinstance(services, AppServices)
            # Should log a warning about the missing catalog
            mock_logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_initialize_continues_without_a_routing_policy(self, mock_env):
        """Test that initialize continues, with a warning, when no routing policy is configured."""
        with (
            patch("serving.servers.bootstrap._init_db_logger", return_value=None),
            patch(
                "serving.servers.bootstrap._init_router_and_models",
                new=AsyncMock(return_value=({}, [])),
            ),
            patch("serving.servers.bootstrap.logger") as mock_logger,
        ):
            services = await bootstrap.initialize()

            # Should still return services
            assert isinstance(services, AppServices)
            # Routing manager is optional, so None is acceptable
            assert services.routing_manager is None or isinstance(
                services.routing_manager, RoutingManager
            )
            # Should log a warning about the missing routing configuration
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
    db_logger = AsyncMock()
    db_logger.pool = object()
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
    refresh_loops: list[dict] = []

    async def record_refresh_loop(resolver, registry, **kwargs):
        refresh_loops.append({"resolver": resolver, **kwargs})

    with (
        patch("serving.servers.bootstrap._init_db_logger", return_value=db_logger),
        patch(
            "serving.servers.bootstrap._init_router_and_models",
            new=AsyncMock(return_value=({}, [])),
        ),
        patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
        patch("serving.servers.bootstrap.PostgresOperationalStore", return_value=AsyncMock()),
        patch("serving.servers.bootstrap.CachedOperationalStore", return_value=store),
        patch("serving.servers.bootstrap.ResponseStore", return_value=AsyncMock()),
        patch("serving.servers.bootstrap.BatchStore", return_value=AsyncMock()),
        patch(
            "serving.servers.bootstrap._refresh_route_state_snapshots",
            new=record_refresh_loop,
        ),
    ):
        services = await bootstrap.initialize()
        for _ in range(10):
            await asyncio.sleep(0)

    resolver = services.route_state_resolver
    assert resolver is not None
    assert services.router.route_state_resolver is resolver
    # Writes wait for a snapshot they can trust; routing reads the empty one.
    assert resolver.ready is False
    (loop,) = refresh_loops
    assert loop["resolver"] is resolver
    apply_removals = loop["apply_removals"]
    assert apply_removals is not None

    # The read recovers: the loop reloads the states, then runs the removals.
    services.router.register_route(
        "m", [(_RouteAdapter("m:first-api"), 1.0), (_RouteAdapter("m:deleted-api"), 1.0)]
    )
    store.list_all_provider_route_states = AsyncMock(
        return_value=[
            {"model_id": "m", "route_id": "m:deleted-api", "disabled": False, "removed": True}
        ]
    )
    assert await resolver.load_all() is True
    assert resolver.ready is True
    await apply_removals()

    assert [entry[2] for entry in services.router.routes["m"].raw_adapters] == ["m:first-api"]


# --- Batch inference wiring ---------------------------------------------------


@contextmanager
def _database_boot(batch_store):
    """Stub a database-backed initialize() whose batch store is ``batch_store``.

    The cached operational store is a ``MagicMock`` whose async ``get_setting``
    returns ``None``, the absent-policy state startup's accounting-policy load
    reads as legacy USD. Yields the pool and the ``BatchStore`` class double.
    """
    db_logger = AsyncMock()
    db_logger.pool = object()
    # Startup loads the accounting policy through the operational store's async
    # ``get_setting``; a bare MagicMock would make that await raise TypeError.
    # ``None`` is the absent-policy state: legacy USD with an identity rate.
    cached_store = MagicMock()
    cached_store.get_setting = AsyncMock(return_value=None)
    with (
        patch("serving.servers.bootstrap._init_db_logger", return_value=db_logger),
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
        yield db_logger.pool, store_class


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


@pytest.mark.asyncio
async def test_initialize_without_a_database_has_no_batch_store(mock_env):
    with (
        patch("serving.servers.bootstrap._init_db_logger", return_value=None),
        patch(
            "serving.servers.bootstrap._init_router_and_models",
            new=AsyncMock(return_value=({}, [])),
        ),
        patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
        patch("serving.servers.bootstrap.BatchStore") as batch_store_class,
    ):
        services = await bootstrap.initialize()

    batch_store_class.assert_not_called()
    assert services.batch_store is None
    assert services.batch_model_limits is None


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


def test_the_batch_scheduler_starts_only_with_a_batch_store(batch_scheduler_class):
    services = AppServices(router=FixedRouter())

    bootstrap.start_batch_scheduler(object(), services)

    assert batch_scheduler_class.instances == []
    assert services.batch_scheduler is None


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


def test_the_batch_scheduler_gets_caps_when_none_were_built(batch_scheduler_class):
    from serving.batch.model_limits import BatchModelLimits

    store = MagicMock()
    services = AppServices(router=FixedRouter(), batch_store=store)

    bootstrap.start_batch_scheduler(object(), services)

    (scheduler,) = batch_scheduler_class.instances
    assert isinstance(scheduler.limits, BatchModelLimits)
    assert services.batch_model_limits is scheduler.limits


def test_a_batch_scheduler_that_fails_to_start_leaves_the_gateway_up(batch_scheduler_class):
    def broken_start(self):
        raise RuntimeError("boom")

    batch_scheduler_class.start = broken_start
    services = AppServices(router=FixedRouter(), batch_store=MagicMock())

    with patch("serving.servers.bootstrap.logger") as mock_logger:
        bootstrap.start_batch_scheduler(object(), services)

    assert services.batch_scheduler is None
    mock_logger.exception.assert_called_once()


def test_the_batch_scheduler_ignores_services_without_batch_fields(batch_scheduler_class):
    """The lifespan tests hand over a bare object as their services."""
    bootstrap.start_batch_scheduler(object(), object())

    assert batch_scheduler_class.instances == []


@pytest.mark.asyncio
async def test_shutdown_stops_the_batch_scheduler_before_the_stores():
    order: list[str] = []
    scheduler = MagicMock()
    scheduler.stop = AsyncMock(side_effect=lambda: order.append("batch scheduler"))
    db_logger = MagicMock()
    db_logger.cleanup = AsyncMock(side_effect=lambda: order.append("db logger"))
    log_store = MagicMock()
    log_store.cleanup = AsyncMock(side_effect=lambda: order.append("log store"))
    operational_store = MagicMock()
    operational_store.cleanup = AsyncMock(side_effect=lambda: order.append("operational store"))
    services = AppServices(
        router=FixedRouter(),
        db_logger=db_logger,
        log_store=log_store,
        operational_store=operational_store,
        batch_store=MagicMock(),
        batch_scheduler=scheduler,
    )

    await bootstrap.shutdown(services)

    scheduler.stop.assert_awaited_once()
    assert order[0] == "batch scheduler"
    assert set(order) == {"batch scheduler", "db logger", "log store", "operational store"}
    assert services.batch_scheduler is None


@pytest.mark.asyncio
async def test_shutdown_carries_on_when_the_batch_scheduler_fails_to_stop():
    scheduler = MagicMock()
    scheduler.stop = AsyncMock(side_effect=RuntimeError("stuck"))
    db_logger = MagicMock()
    db_logger.cleanup = AsyncMock()
    services = AppServices(router=FixedRouter(), db_logger=db_logger, batch_scheduler=scheduler)

    with patch("serving.servers.bootstrap.logger") as mock_logger:
        await bootstrap.shutdown(services)

    mock_logger.exception.assert_any_call("Batch scheduler shutdown failed")
    db_logger.cleanup.assert_awaited_once()


@pytest.mark.asyncio
async def test_experiments_start_with_their_resolver_and_results_and_read_the_request_log():
    from serving.servers.routers.completions_logging import CompletionsLogger
    from tests.fixtures.experiments import FakeResolver, FakeResultStore, FakeSettings

    logger = CompletionsLogger(log_store=None)
    router = FixedRouter()
    response_store = MagicMock()
    services = AppServices(
        router=router,
        db_logger=MagicMock(),
        runtime_settings=FakeSettings(),
        completions_logger=logger,
        responses_store=response_store,
        experiment_resolver=FakeResolver(),
        experiment_store=FakeResultStore(),
    )

    await bootstrap._start_experiments(services)
    try:
        runner = services.experiment_runner
        assert runner is not None
        assert logger._log_observer == runner.observe_log
        # A shadow reads the live route table and the user's stored conversations.
        assert runner._live.router is router
        assert runner._live.response_store is response_store
        assert runner._live.pricing_lookup is not None
    finally:
        await bootstrap._stop_experiments(services)
    assert services.experiment_runner is None
    assert logger._log_observer is None


@pytest.mark.asyncio
async def test_without_their_resolver_or_results_store_experiments_do_not_start():
    from tests.fixtures.experiments import FakeResolver, FakeResultStore

    for resolver, store in ((None, FakeResultStore()), (FakeResolver(), None)):
        services = AppServices(
            router=FixedRouter(),
            db_logger=MagicMock(),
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
        db_logger=MagicMock(),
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
    db_logger = MagicMock()
    db_logger.cleanup = AsyncMock(side_effect=lambda: order.append("db logger"))
    services = AppServices(
        router=FixedRouter(),
        db_logger=db_logger,
        log_store=log_store,
        batch_scheduler=scheduler,
        experiment_runner=runner,
    )

    await bootstrap.shutdown(services)

    runner.stop.assert_awaited_once()
    assert order[:2] == ["batch scheduler", "experiments"]
    assert services.experiment_runner is None


@pytest.mark.asyncio
async def test_shutdown_carries_on_when_experiments_fail_to_stop():
    runner = MagicMock()
    runner.stop = AsyncMock(side_effect=RuntimeError("stuck"))
    db_logger = MagicMock()
    db_logger.cleanup = AsyncMock()
    services = AppServices(router=FixedRouter(), db_logger=db_logger, experiment_runner=runner)

    with patch("serving.servers.bootstrap.logger") as mock_logger:
        await bootstrap.shutdown(services)

    mock_logger.exception.assert_any_call("Experiments shutdown failed")
    db_logger.cleanup.assert_awaited_once()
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


async def _until(condition) -> None:
    """Let background tasks run until ``condition()`` holds."""
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0)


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
