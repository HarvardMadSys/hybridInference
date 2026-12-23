"""Unit tests for ModelRouterRegistry (config-driven dispatch)."""

from __future__ import annotations

import pytest


def _switch_strategy(reg, model_id: str, strategy: str) -> None:
    """Switch ``model_id`` to ``strategy`` through the registry's prepare/commit API."""
    reg.commit_router_strategy_change(reg.prepare_router_strategy_change(model_id, strategy))


@pytest.fixture
def staged_nimbus_table():
    """Stage the local and cloud routes before publishing the model."""
    from routing.routers import FixedRouter
    from serving.adapters import ModelConfig, OpenAICompatAdapter

    fixed = FixedRouter()
    local = OpenAICompatAdapter(
        ModelConfig(
            id="m",
            name="m",
            provider="engine",
            endpoint_id="local",
            base_url="http://localhost:18000/v1",
            admission="nimbus",
            deployment_type="self_hosted",
            admission_lease_socket="/run/nimbus/test.sock",
        )
    )
    cloud = OpenAICompatAdapter(
        ModelConfig(
            id="m",
            name="m",
            provider="cloud",
            endpoint_id="remote",
            base_url="https://cloud.example/v1",
        )
    )
    fixed.register_route("m", [(local, 1.0), (cloud, 1.0)], aliases=["alias"], published=False)
    return fixed


@pytest.mark.unit
class TestModelRouterRegistry:
    def test_runtime_nimbus_params_are_staged_validated_and_cleared(self, staged_nimbus_table):
        from routing.model_router_registry import ModelRouterRegistry

        reg = ModelRouterRegistry({}, shared_fixed_router=staged_nimbus_table)
        params = {"cloud_ttft": {"fixed_ms": 250, "per_input_token_ms": 0.04}}
        reg.validate_router_strategy("alias", "nimbus", nimbus_params=params)
        assert reg.registered_models() == {}

        change = reg.prepare_router_strategy_change("alias", "nimbus", nimbus_params=params)
        assert change.router.model_id == "m"
        assert not change.router.route_problems()
        assert reg.get_router("m") is staged_nimbus_table
        assert reg.get_nimbus_params("alias") is None

        def fail_swap():
            raise RuntimeError("route-table swap failed")

        with pytest.raises(RuntimeError, match="route-table swap failed"):
            reg.commit_router_strategy_change(change, before_publish=fail_swap)
        assert reg.get_router("alias") is staged_nimbus_table
        assert reg.get_nimbus_params("m") is None
        active = reg.commit_router_strategy_change(change)
        normalized = {**params, "routewise": None, "cloud_max_input_tokens": None}
        assert reg.get_nimbus_params("m") == normalized
        assert reg.get_router("alias") is active
        reg.validate_router_strategy("m", "nimbus")
        same = reg.prepare_router_strategy_change("m", "nimbus", nimbus_params=normalized)
        assert same.router is active
        assert reg.prepare_router_strategy_change("alias", "nimbus").router is active

        with pytest.raises(ValueError, match="cloud_ttft"):
            reg.validate_router_strategy("alias", "nimbus", nimbus_params={})
        with pytest.raises(ValueError, match="cloud_max_input_tokens"):
            reg.prepare_router_strategy_change(
                "m", "nimbus", nimbus_params={**params, "cloud_max_input_tokens": 0}
            )
        assert reg.get_router("m") is active
        _switch_strategy(reg, "alias", "fixed")
        assert reg.get_nimbus_params("m") is None
        with pytest.raises(ValueError, match="cloud_ttft"):
            reg.validate_router_strategy("m", "nimbus")

    def test_same_strategy_nimbus_changes_are_fenced_and_reversible(self, staged_nimbus_table):
        from routing.model_router_registry import (
            ModelRouterRegistry,
            StaleRouterStrategyChangeError,
        )

        params = {"cloud_ttft": {"fixed_ms": 250, "per_input_token_ms": 0.04}}
        reg = ModelRouterRegistry(
            {"m": {"router": "nimbus", "router_params": params}},
            shared_fixed_router=staged_nimbus_table,
        )
        original = reg.get_router("m")
        defaults = reg.get_nimbus_params("m")
        updated = {**params, "routewise": {"budget_alpha": 0.4}, "cloud_max_input_tokens": 4096}
        change = reg.prepare_router_strategy_change("alias", "nimbus", nimbus_params=updated)
        assert change.router is not original
        assert change.router.cloud_routewise_router is not None
        assert reg.get_nimbus_params("m") == defaults
        assert not reg.nimbus_uses_routewise("m")
        active = reg.commit_router_strategy_change(change)
        assert reg.runtime_override_for_router(active).strategy == "nimbus"
        assert reg.get_catalog_nimbus_params("alias") == defaults
        assert reg.nimbus_uses_routewise("alias")
        assert reg.get_configured_routewise_params("m") == updated["routewise"]
        stale = reg.prepare_router_strategy_change("m", None)
        assert stale.router.params.model_dump() == defaults

        changed_cap = reg.get_nimbus_params("alias")
        changed_cap["cloud_max_input_tokens"] = 8192
        assert reg.get_nimbus_params("m") == updated
        change = reg.prepare_router_strategy_change("alias", "nimbus", nimbus_params=changed_cap)
        assert change.router is not active
        reg.commit_router_strategy_change(change)
        with pytest.raises(StaleRouterStrategyChangeError):
            reg.commit_router_strategy_change(stale)
        reg._invalidate_router_cache("m")
        assert reg.get_router("alias").params.cloud_max_input_tokens == 8192

        restored = reg.commit_router_strategy_change(reg.prepare_router_strategy_change("m", None))
        assert restored.params.model_dump() == defaults
        assert reg.runtime_override_for_router(restored) is None
        assert reg.get_configured_routewise_params("m") == {}
        reg.commit_router_strategy_change(
            reg.prepare_router_strategy_change("m", "nimbus", nimbus_params=updated)
        )
        reg.clear_router_override("alias")
        assert reg.get_cached_router("m") is None
        assert reg.get_nimbus_params("m") == defaults
        assert not reg.nimbus_uses_routewise("m")

    @pytest.mark.parametrize("strategy", ["nimbus", "routewise"])
    def test_fixed_cloud_preserves_catalog_routewise_defaults(self, staged_nimbus_table, strategy):
        from routing.model_router_registry import ModelRouterRegistry

        rw = {"budget_alpha": 0.4}
        params = {"cloud_ttft": {"fixed_ms": 250, "per_input_token_ms": 0.04}}
        catalog = {**params, "routewise": rw} if strategy == "nimbus" else rw
        reg = ModelRouterRegistry(
            {"m": {"router": strategy, "router_params": catalog}},
            shared_fixed_router=staged_nimbus_table,
        )
        reg.commit_router_strategy_change(
            reg.prepare_router_strategy_change("m", "nimbus", nimbus_params=params)
        )
        assert not reg.nimbus_uses_routewise("m")
        assert reg.get_configured_routewise_params("alias") == rw
        assert reg.get_nimbus_params("m")["routewise"] is None
        assert (reg.get_catalog_nimbus_params("alias") is None) == (strategy == "routewise")
        restored = {**params, "routewise": reg.get_configured_routewise_params("m")}
        reg.commit_router_strategy_change(
            reg.prepare_router_strategy_change("alias", "nimbus", nimbus_params=restored)
        )
        assert reg.nimbus_uses_routewise("m")
        assert reg.get_configured_routewise_params("alias") == rw

    def test_public_model_metadata_accessors_do_not_construct_unknown_router(self):
        from routing.model_router_registry import ModelRouterRegistry
        from routing.routers import FixedRouter

        fixed = FixedRouter()
        reg = ModelRouterRegistry(
            models_config={
                "model": {
                    "router": "routewise",
                    "router_params": {"budget_alpha": 0.4},
                }
            },
            alias_to_model={"alias": "model"},
            shared_fixed_router=fixed,
        )

        assert reg.canonical_model_id("alias") == "model"
        assert reg.has_model("alias") is True
        assert reg.has_model("unknown") is False
        assert reg.get_configured_routewise_params("alias") == {"budget_alpha": 0.4}
        assert reg.get_cached_router("model") is None
        assert reg.registered_models() == {}

        reg.get_router("unknown")
        assert reg.has_model("unknown") is False

    def test_propagates_dependencies_and_rejects_mismatched_fixed_router(self):
        from routing.dependencies import RouterBuildDependencies
        from routing.endpoint_health import EndpointHealthRegistry
        from routing.model_router_registry import ModelRouterRegistry
        from routing.routers import FixedRouter

        health_registry = EndpointHealthRegistry()
        dependencies = RouterBuildDependencies(health_registry=health_registry)
        shared_fixed = FixedRouter(health_registry=health_registry)
        with pytest.raises(ValueError, match="must use RouterBuildDependencies"):
            ModelRouterRegistry(
                models_config={"rw": {"router": "routewise"}},
                dependencies=dependencies,
                shared_fixed_router=FixedRouter(),
            )

        reg = ModelRouterRegistry(
            models_config={"rw": {"router": "routewise"}},
            dependencies=dependencies,
            shared_fixed_router=shared_fixed,
        )
        routewise = reg.get_router("rw")

        assert routewise._health_registry is health_registry
        assert routewise._health_registry is shared_fixed._health_registry

    def test_fixed_router_validation_does_not_build_throwaway(self, monkeypatch):
        from unittest.mock import MagicMock

        import routing.model_router_registry as registry_module
        from routing.model_router_registry import ModelRouterRegistry
        from routing.routers import FixedRouter

        validate = MagicMock()
        build = MagicMock(side_effect=AssertionError("fixed router must not be built"))
        monkeypatch.setattr(registry_module, "validate_router_config", validate)
        monkeypatch.setattr(registry_module, "build_router", build)
        shared_fixed = FixedRouter()
        reg = ModelRouterRegistry(
            models_config={"model": {"router": "fixed"}},
            shared_fixed_router=shared_fixed,
        )

        assert reg.get_router("model") is shared_fixed
        validate.assert_called_once_with("fixed", {}, dependencies=None)
        build.assert_not_called()

    def test_get_without_shared_router_raises_and_caches_nothing(self):
        from routing.model_router_registry import ModelRouterRegistry

        reg = ModelRouterRegistry(models_config={"model": {"router": "fixed"}})

        with pytest.raises(RuntimeError, match="shared FixedRouter is not registered"):
            reg.get_router("model")
        assert reg.registered_models() == {}

    def test_failed_override_construction_preserves_previous_router_and_state(self):
        from pydantic import BaseModel

        from routing.model_router_registry import ModelRouterRegistry
        from routing.routers import FixedRouter
        from routing.strategies import _STRATEGIES, register_strategy

        class _Params(BaseModel):
            model_config = {"extra": "forbid"}

        class _FailingRouter:
            def __init__(self, params=None):
                raise RuntimeError("constructor failed")

        strategy = "__test_failing_override__"
        register_strategy(strategy)((_FailingRouter, _Params))
        shared_fixed = FixedRouter()
        reg = ModelRouterRegistry(
            models_config={"model": {"router": "fixed"}},
            shared_fixed_router=shared_fixed,
        )
        previous = reg.get_router("model")

        try:
            with pytest.raises(RuntimeError, match="constructor failed"):
                _switch_strategy(reg, "model", strategy)

            assert reg.get_router_name("model") == "fixed"
            assert reg.get_router("model") is previous
            assert previous is shared_fixed
        finally:
            _STRATEGIES.pop(strategy, None)

    def test_successful_override_constructs_and_attaches_candidate_once(self):
        from pydantic import BaseModel

        from routing.model_router_registry import ModelRouterRegistry
        from routing.routers import FixedRouter
        from routing.strategies import _STRATEGIES, register_strategy

        class _Params(BaseModel):
            model_config = {"extra": "forbid"}

        class _CountingRouter:
            constructor_calls = 0
            attach_calls = 0

            def __init__(self, params=None):
                type(self).constructor_calls += 1

            def attach_route_table(self, route_table):
                type(self).attach_calls += 1
                self.route_table = route_table

        strategy = "__test_counting_override__"
        register_strategy(strategy)((_CountingRouter, _Params))
        shared_fixed = FixedRouter()
        reg = ModelRouterRegistry(
            models_config={"model": {"router": "fixed"}},
            shared_fixed_router=shared_fixed,
        )

        try:
            _switch_strategy(reg, "model", strategy)
            first = reg.get_router("model")
            second = reg.get_router("model")

            assert first is second
            assert first.route_table is shared_fixed
            assert _CountingRouter.constructor_calls == 1
            assert _CountingRouter.attach_calls == 1
        finally:
            _STRATEGIES.pop(strategy, None)

    def test_prepare_change_is_frozen_and_does_not_publish_candidate(self):
        from dataclasses import FrozenInstanceError

        from routing.model_router_registry import ModelRouterRegistry
        from routing.routers import FixedRouter
        from routing.routewise.router import RouteWiseRouter

        fixed = FixedRouter()
        reg = ModelRouterRegistry(
            models_config={"model": {"router": "fixed"}},
            alias_to_model={"alias": "model"},
            shared_fixed_router=fixed,
        )
        assert reg.get_router("alias") is fixed

        change = reg.prepare_router_strategy_change("alias", "routewise")

        assert change.canonical_model_id == "model"
        assert change.strategy == "routewise"
        assert change.target_override == "routewise"
        assert change.previous_override is None
        assert change.previous_router is fixed
        assert isinstance(change.router, RouteWiseRouter)
        assert reg.get_router_name("model") == "fixed"
        assert reg.get_router("model") is fixed
        assert reg.get_router("alias") is fixed
        with pytest.raises(FrozenInstanceError):
            change.strategy = "fixed"

    def test_clear_override_evicts_without_seeding_and_fences_prepared_change(self):
        from routing.model_router_registry import (
            ModelRouterRegistry,
            StaleRouterStrategyChangeError,
        )
        from routing.routers import FixedRouter

        reg = ModelRouterRegistry(
            models_config={"model": {"router": "fixed"}},
            alias_to_model={"alias": "model"},
            shared_fixed_router=FixedRouter(),
        )
        reg.get_router("alias")
        prepared = reg.prepare_router_strategy_change("model", "routewise")

        reg.clear_router_override("alias")

        assert reg.registered_models() == {}
        with pytest.raises(StaleRouterStrategyChangeError):
            reg.commit_router_strategy_change(prepared)

    def test_runtime_override_for_router_requires_current_canonical_identity(self):
        from routing.model_router_registry import (
            ModelRouterRegistry,
            RouterRuntimeOverride,
        )
        from routing.routers import FixedRouter

        fixed = FixedRouter()
        reg = ModelRouterRegistry(
            models_config={"model": {"router": "fixed"}},
            alias_to_model={"alias": "model"},
            shared_fixed_router=fixed,
        )
        _switch_strategy(reg, "alias", "routewise")
        routewise = reg.get_router("alias")

        assert reg.runtime_override_for_router(routewise) == RouterRuntimeOverride(
            canonical_model_id="model",
            strategy="routewise",
            configured_strategy="fixed",
        )
        assert reg.runtime_override_for_router(fixed) is None

        reg.clear_router_override("model")

        assert reg.runtime_override_for_router(routewise) is None

    def test_runtime_override_for_router_rejects_ambiguous_shared_identity(self):
        from routing.model_router_registry import ModelRouterRegistry
        from routing.routers import FixedRouter

        fixed = FixedRouter()
        reg = ModelRouterRegistry(
            models_config={
                "first": {"router": "routewise"},
                "second": {"router": "routewise"},
            },
            shared_fixed_router=fixed,
        )
        _switch_strategy(reg, "first", "fixed")
        _switch_strategy(reg, "second", "fixed")

        with pytest.raises(RuntimeError, match="multiple effective runtime overrides"):
            reg.runtime_override_for_router(fixed)

    def test_get_router_unknown_strategy_raises(self):
        from routing.model_router_registry import ModelRouterRegistry

        reg = ModelRouterRegistry(
            models_config={"x": {"router": "made-up-strategy"}},
            default_router_name="fixed",
        )
        with pytest.raises(ValueError) as exc:
            reg.get_router("x")
        assert "made-up-strategy" in str(exc.value)

    def test_get_router_fixed_returns_shared_instance_with_routes(self):
        """The 'fixed' strategy must return the bound shared FixedRouter,
        and it must already have the model's routes registered (regression
        for Copilot review on PR #413: build_router('fixed', ...)
        previously returned a fresh empty FixedRouter, causing
        'No route configured for model' at request time)."""
        from unittest.mock import MagicMock

        from routing.model_router_registry import ModelRouterRegistry
        from routing.routers import FixedRouter

        # Build a shared FixedRouter and pre-register a route on it the way
        # bootstrap.initialize() does via register_from_models_document.
        shared_fixed = FixedRouter()
        adapter = MagicMock()
        adapter.config.provider = "openai_compat"
        adapter.config.endpoint_id = "openai_compat"
        shared_fixed.register_route("glm-4.7", [(adapter, 1.0)])

        reg = ModelRouterRegistry(
            models_config={"glm-4.7": {"router": "fixed"}},
            default_router_name="fixed",
            shared_fixed_router=shared_fixed,
        )

        router = reg.get_router("glm-4.7")
        # Same instance as the bound shared FixedRouter.
        assert router is shared_fixed
        # Routes registered on the shared instance are visible.
        assert "glm-4.7" in router.routes

    def test_routewise_router_is_scoped_to_the_model_it_was_built_for(self):
        """A RouteWise model must not pull the whole fleet into its route state.

        The shared FixedRouter carries every model. Binding it unscoped made a
        router built for one model classify all of them, so its background
        latency probe sent real upstream requests for models routed by
        ``fixed`` — including admin-only ones it must never call.
        """
        from unittest.mock import MagicMock

        from routing.model_router_registry import ModelRouterRegistry
        from routing.routers import FixedRouter

        def _adapter(model_id: str) -> MagicMock:
            adapter = MagicMock()
            adapter.config.id = model_id
            adapter.config.provider = "openai_compat"
            adapter.config.endpoint_id = f"{model_id}:api"
            adapter.config.provider_type = "on_demand"
            adapter.config.on_demand = False
            adapter.config.pricing = {"prompt": "1.0", "completion": "2.0"}
            adapter.config.pricing_currency = "USD"
            return adapter

        shared_fixed = FixedRouter()
        shared_fixed.register_route("routed-by-routewise", [(_adapter("routed-by-routewise"), 1.0)])
        shared_fixed.register_route("routed-by-fixed", [(_adapter("routed-by-fixed"), 1.0)])
        shared_fixed.register_route(
            "admin-only-model",
            [(_adapter("admin-only-model"), 1.0)],
            required_role="admin",
        )

        reg = ModelRouterRegistry(
            models_config={
                "routed-by-routewise": {"router": "routewise"},
                "routed-by-fixed": {"router": "fixed"},
                "admin-only-model": {"router": "fixed"},
            },
            default_router_name="fixed",
            shared_fixed_router=shared_fixed,
        )

        router = reg.get_router("routed-by-routewise")

        assert set(router.route_candidates) == {"routed-by-routewise"}
        assert set(router._endpoint_adapter) == {"routed-by-routewise:api"}
        assert router._probe_lease_key() == "routewise-probe:routed-by-routewise"

    def test_refresh_route_tables_reaches_every_router_after_one_fails(self):
        """One model's invalid routes must not keep another model on its old weights."""
        from types import SimpleNamespace

        from routing.model_router_registry import ModelRouterRegistry
        from routing.routers import FixedRouter
        from tests.fixtures.routewise import _make_adapter

        overrides: dict[str, dict[str, float]] = {}
        fixed = FixedRouter()
        # Two limits for one quota pool are refused, but a weight-0 route is not checked.
        fixed.register_route(
            "bad",
            [
                (
                    _make_adapter(
                        model_id="bad",
                        provider_type="quota",
                        endpoint_id=endpoint_id,
                        quota={"limit": limit},
                        quota_pool="shared",
                    ),
                    weight,
                )
                for endpoint_id, limit, weight in (("bad:a", 5, 1.0), ("bad:b", 9, 0.0))
            ],
        )
        fixed.register_route(
            "good",
            [
                (_make_adapter(model_id="good", endpoint_id=endpoint_id), 1.0)
                for endpoint_id in ("good:a", "good:b")
            ],
        )
        fixed.weight_override_resolver = SimpleNamespace(
            get_snapshot_for_model=lambda model_id: overrides.get(model_id, {})
        )
        reg = ModelRouterRegistry(
            {"bad": {"router": "routewise"}, "good": {"router": "routewise"}},
            shared_fixed_router=fixed,
        )
        reg.get_router("bad")
        good = reg.get_router("good")

        overrides.update(bad={"bad:b": 1.0}, good={"good:b": 0.0})
        with pytest.raises(ValueError, match="quota_pool"):
            reg.refresh_route_tables()

        assert [c.endpoint_id for c in good.route_candidates["good"]] == ["good:a"]

    def test_refresh_route_tables_deduplicates_aliases_and_uses_public_capability(self):
        from routing.model_router_registry import ModelRouterRegistry

        class _RefreshableRouter:
            def __init__(self) -> None:
                self.refresh_calls = 0

            def refresh_route_table(self) -> None:
                self.refresh_calls += 1

        router = _RefreshableRouter()
        reg = ModelRouterRegistry(models_config={})
        reg._cache.update({"canonical": router, "alias": router})

        reg.refresh_route_tables()

        assert router.refresh_calls == 1
