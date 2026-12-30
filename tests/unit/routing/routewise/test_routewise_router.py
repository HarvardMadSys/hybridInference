"""Tests for the RouteWise router: selection, resource pools, latency, hedging wiring."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import threading
import time
import weakref
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import routing.routewise.router as routewise_router_module
from routing.routers import RoutingObservation
from routing.routewise.candidates import QuotaSource
from routing.routewise.config import RouteWiseConfig
from routing.routewise.decisions import ProviderReservation, RoutingDecision, RoutingTrace
from routing.routewise.hedging import HedgedAdapter
from routing.routewise.quota import ProviderQuotaSnapshotStore
from routing.routewise.router import (
    ProviderType,
    RouteWiseRouter,
    _claim_probe_limit,
    _effective_probe_limit,
    _probe_concurrency_gate,
    _ProbeConcurrencyGate,
)
from serving.schemas_admin import ProviderQuotaResult, ProviderQuotaUsage
from tests.fixtures.routewise import (
    _FakeRouteTable,
    _make_adapter,
    _make_router_with_quota_and_api,
    _make_router_with_two_api,
    _quota_pool,
    _seed_quota_snapshots,
    _warm_envelope,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bound_adapter(executor):
    """Return the adapter a decision's executor is bound to.

    A decision names a leaf that executes one adapter, so tests asserting which
    endpoint was chosen unwrap it rather than comparing the executor itself.
    """
    return getattr(executor, "adapter", executor)


class _StatusError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _unreserved_decision(
    adapter: Any,
    *,
    metadata: dict[str, Any] | None = None,
) -> RoutingDecision:
    """Build an execution decision for tests that exercise an adapter directly."""
    return RoutingDecision(
        adapter=adapter,
        reservation=ProviderReservation(),
        metadata=metadata if metadata is not None else {},
        trace=RoutingTrace(),
    )


def _conc_pool(router: RouteWiseRouter):
    """Return the router's only concurrency pool (single-pool test fixtures)."""
    return next(iter(router.concurrency_pools.values()))


# ---------------------------------------------------------------------------
# Scaffold tests (retained from PR-2)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestRouteWiseRouterScaffold:
    def test_unregistered_model_raises(self):
        """Requesting an unknown model raises ValueError."""
        fr = _FakeRouteTable()
        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        with pytest.raises(ValueError, match="no route"):
            router._select_decision("nonexistent", {})

    def test_rebuild_preserves_profiles_for_remaining_endpoints(self):
        """Rebuilds should keep latency history for endpoints still in RouteWise."""
        disabled_adapter = _make_adapter(
            model_id="model-a",
            provider_type="on_demand",
            endpoint_id="model-a:disabled",
        )
        active_adapter = _make_adapter(
            model_id="model-a",
            provider_type="on_demand",
            endpoint_id="model-a:active",
        )
        other_model_adapter = _make_adapter(
            model_id="model-b",
            provider_type="on_demand",
            endpoint_id="model-b:api",
        )
        fr = _FakeRouteTable()
        fr.add("model-a", [(disabled_adapter, 1.0), (active_adapter, 1.0)])
        fr.add("model-b", [(other_model_adapter, 1.0)])

        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        now = time.time()
        router._latency_profiles["model-a:disabled"].record(now, 200.0)
        router._latency_profiles["model-a:active"].record(now, 300.0)
        router._latency_profiles["model-b:api"].record(now, 400.0)
        router._latency_history_priors_ms.update(
            {
                "model-a:disabled": 200.0,
                "model-a:active": 300.0,
                "model-b:api": 400.0,
            }
        )
        active_profile = router._latency_profiles["model-a:active"]
        other_model_profile = router._latency_profiles["model-b:api"]

        fr.weight_overrides["model-a:disabled"] = 0.0
        router._rebuild_from_route_table()

        assert "model-a:disabled" not in router._latency_profiles
        assert "model-a:disabled" not in router._latency_history_priors_ms
        assert router._latency_profiles["model-a:active"] is active_profile
        assert router._latency_profiles["model-b:api"] is other_model_profile
        assert router._latency_profiles["model-a:active"].sample_count(now) == 1
        assert router._latency_profiles["model-b:api"].sample_count(now) == 1
        assert router._latency_history_priors_ms == {
            "model-a:active": 300.0,
            "model-b:api": 400.0,
        }

    def test_unknown_provider_type_raises(self):
        """Unknown provider_type values are rejected."""
        adapter = _make_adapter(provider_type="unknown_tier")
        fr = _FakeRouteTable()
        fr.add("test-model", [(adapter, 1.0)])

        with pytest.raises(ValueError, match="provider_type must be one of"):
            RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

    def test_subscription_only_route_uses_reference_api_price_for_value(self):
        """Routes without S_A can still price requests with reference_api_price."""
        quota_adapter = _make_adapter(provider_type="quota")
        fr = _FakeRouteTable()
        fr.add("test-model", [(quota_adapter, 1.0)])

        router = RouteWiseRouter(
            route_table=fr,
            config=RouteWiseConfig(reference_api_price={"prompt": "2.0", "completion": "4.0"}),
        )

        prediction = router.predictor.predict("test-model", 1000)
        assert router._reference_api_cost(
            "test-model", prompt_tokens=1000, output_tokens=prediction.tokens
        ) == pytest.approx(0.004048)

    def test_quota_source_without_snapshot_masks_quota_candidate(self):
        """Provider-backed S_Q is not feasible until a quota snapshot exists."""
        source = {
            "provider": "chutes",
            "usage_label": "Daily requests",
            "unit": "requests",
        }
        quota_adapter = _make_adapter(
            provider_type="quota",
            quota_source=source,
            endpoint_id="test-model:quota-provider",
        )
        api_adapter = _make_adapter(
            provider_type="on_demand",
            endpoint_id="test-model:api-provider",
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(quota_adapter, 0.5), (api_adapter, 0.5)])

        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

        selected = _bound_adapter(
            router._select_decision("test-model", {"prompt_tokens": 1000}).adapter
        )

        assert selected is api_adapter
        assert router._quota_sources() == [
            QuotaSource(provider="chutes", usage_label="Daily requests", unit="requests")
        ]

    def test_upstream_override_quota_uses_local_limit_fallback(self):
        """Upstream-overridden S_Q uses quota.limit as local request-count state."""
        source = {
            "provider": "chutes",
            "usage_label": "Daily requests",
            "unit": "requests",
        }
        quota_adapter = _make_adapter(
            provider_type="quota",
            quota_source=source,
            quota={"limit": 5000},
            endpoint_id="test-model:quota-provider",
            route_metadata={
                "route_provider": "chutes",
                "upstream_provider": "openrouter",
                "provider_type": "quota",
            },
        )
        api_adapter = _make_adapter(
            provider_type="on_demand",
            prompt_price="3.0",
            completion_price="15.0",
            endpoint_id="test-model:api-provider",
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(quota_adapter, 0.5), (api_adapter, 0.5)])

        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        _warm_envelope(router, lower=0.0000001, upper=0.001)

        decision = router._select_decision(
            "test-model",
            {"prompt_tokens": 1000, "request_id": "req-local-fallback"},
        )

        assert _bound_adapter(decision.adapter) is quota_adapter
        assert router._quota_sources() == []
        source_obj = QuotaSource(provider="chutes", usage_label="Daily requests", unit="requests")
        assert router.quota_snapshots.get(source_obj) is None
        pool_id = next(iter(router.quota_pools))
        pool = _quota_pool(router)
        assert pool.source == QuotaSource(
            provider="local",
            usage_label=f"routewise:{pool_id}",
            unit="requests",
        )
        snapshot = router.quota_snapshots.get(pool.source)
        assert snapshot is not None
        assert snapshot.limit == 5000
        assert snapshot.remaining == 4999
        assert decision.metadata["quota_remaining"] == 4999

    def test_upstream_override_quota_fallback_does_not_mask_shared_source(self):
        """A local fallback pool must not suppress real refresh for another pool."""
        source = {
            "provider": "chutes",
            "usage_label": "Daily requests",
            "unit": "requests",
        }
        override_adapter = _make_adapter(
            provider_type="quota",
            quota_source=source,
            quota={"limit": 5000},
            quota_pool="override-pool",
            endpoint_id="test-model:override-quota",
            route_metadata={
                "route_provider": "chutes",
                "upstream_provider": "openrouter",
                "provider_type": "quota",
            },
        )
        normal_adapter = _make_adapter(
            model_id="other-model",
            provider_type="quota",
            quota_source=source,
            quota={"limit": 5000},
            quota_pool="normal-pool",
            endpoint_id="other-model:normal-quota",
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(override_adapter, 1.0)])
        fr.add("other-model", [(normal_adapter, 1.0)])

        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        source_obj = QuotaSource(provider="chutes", usage_label="Daily requests", unit="requests")

        assert router.quota_pools["override-pool"].source == QuotaSource(
            provider="local",
            usage_label="routewise:override-pool",
            unit="requests",
        )
        assert router.quota_pools["normal-pool"].source == source_obj
        assert router._quota_sources() == [source_obj]

    @pytest.mark.asyncio
    async def test_quota_source_snapshot_enables_quota_candidate(self):
        """Provider-backed S_Q uses the fetched Chutes quota fraction."""
        source = {
            "provider": "chutes",
            "usage_label": "Daily requests",
            "unit": "requests",
        }
        quota_adapter = _make_adapter(
            provider_type="quota",
            quota_source=source,
            endpoint_id="test-model:quota-provider",
        )
        api_adapter = _make_adapter(
            provider_type="on_demand",
            prompt_price="3.0",
            completion_price="15.0",
            endpoint_id="test-model:api-provider",
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(quota_adapter, 0.5), (api_adapter, 0.5)])

        async def fake_fetch_chutes() -> list[ProviderQuotaResult]:
            return [
                ProviderQuotaResult(
                    name="chutes",
                    display_name="Chutes",
                    key_configured=True,
                    key_masked="***",
                    fetched_at=None,
                    ok=True,
                    error=None,
                    usages=[
                        ProviderQuotaUsage(
                            label="Daily requests",
                            used=10.0,
                            limit=100.0,
                            unit="requests",
                            reset_at=None,
                        )
                    ],
                )
            ]

        config = RouteWiseConfig()
        router = RouteWiseRouter(route_table=fr, config=config)
        _warm_envelope(router, lower=0.0000001, upper=0.001)
        router.quota_snapshots = ProviderQuotaSnapshotStore(fetchers={"chutes": fake_fetch_chutes})
        # Snapshot pools hold a store reference; rebuild after swapping it.
        router._build_resource_pools()
        await router.refresh_quota_snapshots_once()

        decision = router._select_decision(
            "test-model",
            {"prompt_tokens": 1000, "request_id": "req-with-snapshot"},
        )

        assert _bound_adapter(decision.adapter) is quota_adapter
        snapshot = router.quota_snapshots.get(
            QuotaSource(provider="chutes", usage_label="Daily requests", unit="requests")
        )
        assert snapshot is not None
        assert snapshot.remaining == 89
        assert decision.metadata["quota_remaining"] == 89
        assert decision.metadata["quota_source"] == source

    def test_multi_worker_guard_does_not_block_api_only_routes(self, monkeypatch):
        """API-only RouteWise routes remain safe with multiple workers."""
        monkeypatch.setenv("WEB_CONCURRENCY", "2")

        api_adapter = _make_adapter(provider_type="on_demand")
        fr = _FakeRouteTable()
        fr.add("test-model", [(api_adapter, 1.0)])

        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        assert _bound_adapter(router._select_decision("test-model", {}).adapter) is api_adapter

    def test_injected_worker_count_enforces_stateful_guard_without_env(self, monkeypatch):
        """Explicit worker_count overrides env detection when validating stateful routes."""
        for key in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS", "WORKERS"):
            monkeypatch.delenv(key, raising=False)

        conc_adapter = _make_adapter(
            provider_type="concurrency",
            concurrency={"limit": 2},
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(conc_adapter, 1.0)])

        with pytest.raises(RuntimeError, match="single backend worker"):
            RouteWiseRouter(route_table=fr, config=RouteWiseConfig(), worker_count=2)

        # Explicitly injecting worker_count=1 overrides multi-worker env vars.
        monkeypatch.setenv("WEB_CONCURRENCY", "4")
        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig(), worker_count=1)
        assert "test-model" in router.route_candidates

    def test_workers_env_var_does_not_trigger_multiworker_guard(self, monkeypatch):
        """WORKERS alone is not a worker-count env key (parity with serving.utils.workers)."""
        from routing.dependencies import RouterBuildDependencies
        from routing.endpoint_health import EndpointHealthRegistry
        from routing.strategies import build_router
        from serving.utils.workers import configured_worker_count

        for key in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("WORKERS", "4")

        conc_adapter = _make_adapter(
            endpoint_id="test-model:conc",
            provider_type="concurrency",
            concurrency={"limit": 2},
        )
        quota_adapter = _make_adapter(
            endpoint_id="test-model:quota",
            provider_type="quota",
            quota={"limit": 100},
            quota_source={
                "provider": "chutes",
                "usage_label": "Daily requests",
                "unit": "requests",
            },
        )
        api_adapter = _make_adapter(endpoint_id="test-model:api", provider_type="on_demand")
        fr = _FakeRouteTable()
        fr.add("test-model", [(conc_adapter, 1.0), (quota_adapter, 1.0), (api_adapter, 1.0)])

        direct_router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        assert "test-model" in direct_router.route_candidates

        assert configured_worker_count() is None
        deps = RouterBuildDependencies(
            health_registry=EndpointHealthRegistry(),
            worker_count=configured_worker_count() or 1,
        )
        built_router = build_router("routewise", {}, dependencies=deps)
        assert isinstance(built_router, RouteWiseRouter)
        assert built_router._worker_count == 1
        built_router.attach_route_table(fr, model_scope={"test-model"})
        assert "test-model" in built_router.route_candidates

    def _two_model_table(self):
        """Return a shared table holding this router's model plus a foreign one."""
        mine = _make_adapter(model_id="mine", endpoint_id="mine:api")
        theirs = _make_adapter(model_id="theirs", endpoint_id="theirs:api")
        table = _FakeRouteTable()
        table.add("mine", [(mine, 1.0)])
        table.add("theirs", [(theirs, 1.0)])
        return table, mine, theirs

    @pytest.mark.asyncio
    async def test_model_scope_keeps_foreign_endpoints_out_of_probe_targets(self):
        """The regression: probing must not call a model this router never routes."""
        table, mine, theirs = self._two_model_table()

        async def stream(_messages, **_params):
            yield {"choices": [{"delta": {"content": "x"}}]}

        mine.stream_chat_completion = stream
        theirs.stream_chat_completion = AsyncMock(side_effect=AssertionError("probed foreign"))

        router = RouteWiseRouter(config=RouteWiseConfig())
        router.attach_route_table(table, model_scope={"mine"})

        results = await router.run_probe_once(idle_only=False)

        assert [result.endpoint_id for result in results] == ["mine:api"]
        theirs.stream_chat_completion.assert_not_called()
        # The DB lease key doubles as the operator-visible scope signal.
        assert router._probe_lease_key() == "routewise-probe:mine"

    def test_public_route_table_refresh_rebuilds_under_commit_lock(self, monkeypatch):
        router = RouteWiseRouter(config=RouteWiseConfig())

        class _RecordingLock:
            def __init__(self) -> None:
                self.depth = 0

            def __enter__(self) -> _RecordingLock:
                self.depth += 1
                return self

            def __exit__(self, *_exc_info: object) -> None:
                self.depth -= 1

        commit_lock = _RecordingLock()
        rebuild_depths: list[int] = []

        def _record_rebuild() -> None:
            rebuild_depths.append(commit_lock.depth)

        router._route_commit_lock = commit_lock
        monkeypatch.setattr(router, "_rebuild_from_route_table", _record_rebuild)

        router.refresh_route_table()

        assert rebuild_depths == [1]
        assert commit_lock.depth == 0

    def test_refresh_of_a_replaced_router_leaves_the_shared_pools_alone(self):
        """Only the runtime-state owner, or a staged router, may rebuild on refresh."""
        replaced, _conc, _api = _make_router_with_conc_and_api(concurrency_limit=4)
        (pool_id,) = replaced.concurrency_pools
        raised, _conc, _api = _make_router_with_conc_and_api(concurrency_limit=20)
        owner = RouteWiseRouter(
            config=RouteWiseConfig(),
            runtime_state=replaced.runtime_state,
            stage_runtime_state=True,
        )
        owner.attach_route_table(raised.route_table)

        # The replaced router still owns the state, and a staged one may prepare its routes.
        replaced.refresh_route_table()
        owner.refresh_route_table()
        assert replaced._resolve_concurrency_pool(pool_id).limit == 4
        assert owner._staged_concurrency_limits == {pool_id: 20}

        owner.activate_runtime_state()
        replaced.refresh_route_table()

        assert owner._resolve_concurrency_pool(pool_id).limit == 20

    def test_constructor_does_not_dispatch_to_overridden_public_refresh(self):
        route_table = _FakeRouteTable()
        route_table.add("test-model", [(_make_adapter(), 1.0)])

        class _Subclass(RouteWiseRouter):
            def refresh_route_table(self) -> None:
                raise AssertionError("subclass refresh called before initialization completed")

        router = _Subclass(route_table=route_table, config=RouteWiseConfig())

        assert set(router.route_candidates) == {"test-model"}

    def test_concurrency_adapter_skipped_when_pool_exhausted(self):
        """S_C adapter is not selected when its pool has no free slots."""
        conc = _make_adapter(provider_type="concurrency", concurrency={"limit": 1})
        fr = _FakeRouteTable()
        fr.add("test-model", [(conc, 1.0)])

        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        assert _conc_pool(router).try_acquire() is True
        decision = router._select_decision("test-model", {})
        assert decision is None

    def test_concurrency_adapter_selected_with_route_policy(self):
        """S_C adapter is returned when its route declares a concurrency block."""
        conc = _make_adapter(provider_type="concurrency")
        fr = _FakeRouteTable()
        fr.add("test-model", [(conc, 1.0)])

        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        selected = _bound_adapter(router._select_decision("test-model", {}).adapter)
        assert selected is conc

    def test_a_local_endpoint_configured_as_concurrency_still_participates(self):
        """Execution domain and RouteWise resource type are independent.

        A GPU deployment this gateway runs itself is modelled as a
        concurrency-limited provider -- the paper's generalization to local
        deployments -- so it belongs in the full candidate pool and is gated by
        its concurrency limit, not by its address. Narrowing RouteWise to cloud
        candidates, or letting a local/cloud split stand in for the resource
        model, would drop exactly this candidate.
        """
        local = _make_adapter(
            provider="local",
            provider_type="concurrency",
            concurrency={"limit": 1},
            concurrency_pool="local-gpu-pool",
            endpoint_id="test-model:local-11434",
        )
        local.config.base_url = "http://localhost:11434/v1"
        remote = _make_adapter(provider_type="on_demand", endpoint_id="test-model:zai-api")
        fr = _FakeRouteTable()
        fr.add("test-model", [(local, 1.0), (remote, 1.0)])

        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

        by_endpoint = {c.endpoint_id: c for c in router.route_candidates["test-model"]}
        assert set(by_endpoint) == {"test-model:local-11434", "test-model:zai-api"}, (
            "a locally run candidate must stay in RouteWise's pool"
        )
        assert by_endpoint["test-model:local-11434"].provider_type is ProviderType.CONCURRENCY

        # Its resource model still applies: with the only slot taken, the local
        # candidate is not selectable and the on-demand one is.
        assert _conc_pool(router).try_acquire() is True
        decision = router._select_decision("test-model", {})
        assert decision is not None
        assert _bound_adapter(decision.adapter) is remote


# ---------------------------------------------------------------------------
# Quota / API decision logic tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestRouteWiseQuotaDecision:
    def test_routes_to_api_when_value_below_threshold(self):
        """When v_t < theta_Q, RouteWise selects the cheapest S_A adapter."""
        # Very high shadow price bounds so theta_Q >> v_t.
        router, _quota_adapter, api_adapter = _make_router_with_quota_and_api(
            prompt_price="3.0", completion_price="15.0"
        )
        _warm_envelope(router, lower=1000.0, upper=10000.0)
        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)

        initial_remaining = _quota_pool(router).remaining
        selected = _bound_adapter(
            router._select_decision("test-model", {"prompt_tokens": 1000}).adapter
        )
        assert selected is api_adapter
        # No selection-commit: quota unchanged.
        assert _quota_pool(router).remaining == initial_remaining

    def test_no_quota_adapter_always_selects_api(self):
        """Models with only S_A adapters never route to S_Q."""
        api_only = _make_adapter(provider_type="on_demand")
        fr = _FakeRouteTable()
        fr.add("test-model", [(api_only, 1.0)])

        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

        selected = _bound_adapter(
            router._select_decision("test-model", {"prompt_tokens": 1000}).adapter
        )
        assert selected is api_only

    def test_quota_exhausted_routes_to_api(self):
        """When quota is exhausted, PD routes to S_A even if value is high."""
        router, _quota_adapter, api_adapter = _make_router_with_quota_and_api(quota_limit=100)
        _warm_envelope(router, lower=0.0000001, upper=0.001)
        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)

        # Exhaust the quota (100 requests).
        for _ in range(100):
            _quota_pool(router).consume()
        assert _quota_pool(router).remaining == 0

        selected = _bound_adapter(
            router._select_decision("test-model", {"prompt_tokens": 1000}).adapter
        )
        assert selected is api_adapter

    def test_context_prompt_tokens_used(self):
        """Explicit prompt_tokens from context flows into value estimation."""
        router, _, _ = _make_router_with_quota_and_api()
        _warm_envelope(router, lower=0.0000001, upper=0.001)

        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)

        v_small = router._select_decision("test-model", {"prompt_tokens": 100}).metadata["v_t"]
        v_large = router._select_decision("test-model", {"prompt_tokens": 10000}).metadata["v_t"]
        assert v_large > v_small

    def test_prompt_tokens_estimated_from_messages(self):
        """When prompt_tokens is absent, tokens are estimated from messages."""
        router, quota_adapter, _api_adapter = _make_router_with_quota_and_api()
        _warm_envelope(router, lower=0.0000001, upper=0.001)
        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)

        # Build messages with ~4000 chars (~1000 tokens).
        long_msg = "x" * 4000
        context_with_messages = {
            "messages": [{"role": "user", "content": long_msg}],
        }
        # Should still route correctly (not silently use 0 prompt_tokens).
        initial_remaining = _quota_pool(router).remaining
        selected = _bound_adapter(
            router._select_decision("test-model", context_with_messages).adapter
        )
        assert selected is quota_adapter
        # Quota consumed: one request slot.
        consumed = initial_remaining - _quota_pool(router).remaining
        assert consumed == 1

    def test_selection_commit_consumes_quota_at_selection(self):
        """Quota is consumed at selection time, not deferred to observation."""
        router, quota_adapter, _api_adapter = _make_router_with_quota_and_api()
        _warm_envelope(router, lower=0.0000001, upper=0.001)
        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)

        before = _quota_pool(router).remaining
        selected = _bound_adapter(
            router._select_decision("test-model", {"prompt_tokens": 200}).adapter
        )
        assert selected is quota_adapter

        after = _quota_pool(router).remaining
        # Exactly one request slot consumed per selection-commit.
        assert before - after == 1


@pytest.mark.unit
class TestRouteWiseObservation:
    def test_record_observation_updates_predictor(self):
        """Predictor state changes after recording an observation."""
        router, _, _ = _make_router_with_quota_and_api()

        obs = RoutingObservation(
            model_id="test-model",
            endpoint_id="test-model:api-provider",
            ttft_ms=50.0,
            total_latency_ms=200.0,
            token_count=600,
            prompt_tokens=100,
            completion_tokens=500,
            success=True,
            strategy_metadata={"routewise": {"quota_committed": 0.0}},
        )
        router.record_observation(obs)

        # Predictor should have recorded the completion tokens.
        state = router.predictor._model_states.get("test-model")
        assert state is not None
        assert state.count == 1
        assert state.mean == 500.0

    def test_record_observation_does_not_consume_quota(self):
        """Quota is consumed at dispatch time, not in record_observation.

        Even an observation reporting a quota-routed endpoint must not
        double-count quota.
        """
        router, _quota_adapter, _api_adapter = _make_router_with_quota_and_api(quota_limit=5000)

        initial_remaining = _quota_pool(router).remaining

        # Simulate observation from a quota adapter.
        obs = RoutingObservation(
            model_id="test-model",
            endpoint_id="test-model:quota-provider",
            ttft_ms=50.0,
            total_latency_ms=200.0,
            token_count=600,
            prompt_tokens=100,
            completion_tokens=500,
            success=True,
            strategy_metadata={"routewise": {"quota_committed": 0.0}},
        )
        router.record_observation(obs)

        # Quota must NOT change in record_observation.
        assert _quota_pool(router).remaining == initial_remaining

    def test_record_observation_does_not_raise(self):
        """record_observation never raises, even with edge-case data."""
        fr = _FakeRouteTable()
        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        obs = RoutingObservation(
            model_id="unknown-model",
            endpoint_id="unknown:provider",
            ttft_ms=None,
            total_latency_ms=0.0,
            token_count=0,
            prompt_tokens=0,
            completion_tokens=0,
            success=False,
            strategy_metadata={"routewise": {"quota_committed": 0.0}},
        )
        router.record_observation(obs)  # Should not raise.


# ---------------------------------------------------------------------------
# Latency-aware provider selection tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestRouteWiseLayer2:
    def test_record_observation_never_reads_total_latency_as_ttft(self):
        """A non-streaming success is an untimed success, not a TTFT sample.

        Its wall time is mostly the generation the caller asked for, so reading
        it as a TTFT let a few long requests move the LP away from an endpoint.
        """
        config = RouteWiseConfig()
        router, _api_a, _api_b = _make_router_with_two_api(config)
        profile = router._latency_profiles["test-model:api-a"]
        now = time.time()
        profile.record(now, 400.0)

        obs = RoutingObservation(
            model_id="test-model",
            endpoint_id="test-model:api-a",
            ttft_ms=None,
            total_latency_ms=30_000.0,
            token_count=4100,
            prompt_tokens=100,
            completion_tokens=4000,
            success=True,
            strategy_metadata={"routewise": {"quota_committed": 0.0}},
        )
        router.record_observation(obs)

        now = time.time()
        assert profile.sample_count(now) == 1
        assert profile.untimed_success_count(now) == 1
        assert profile.mean_with_errors_sec(
            now,
            error_penalty_ms=60_000.0,
        ) == pytest.approx(0.4)

    def test_latency_history_prior_used_when_live_window_empty(self):
        """Cold endpoints use successful history before the configured fallback."""
        config = RouteWiseConfig(
            latency_window_sec=10.0,
            latency_history_prior_window_sec=3600.0,
            latency_unprofiled_ttft_ms=5000.0,
        )
        router, _api_a, _api_b = _make_router_with_two_api(config)

        counts = router.bootstrap_from_log_rows(
            [
                {
                    "timestamp": 100.0,
                    "model_id": "test-model",
                    "endpoint_id": "test-model:api-a",
                    "ttft_ms": 250,
                    "latency_ms": 700,
                    "status_code": 200,
                    "prompt_tokens": 100,
                    "completion_tokens": 10,
                }
            ],
            include_envelope=False,
        )

        assert counts["latency_prior_samples"] == 1
        assert router._mean_ttft_sec("test-model:api-a", 1000.0) == pytest.approx(0.25)
        assert router._latency_estimate("test-model:api-a", 1000.0)[1] == "history_prior"
        fallback_value, fallback_source = router._latency_estimate("test-model:api-b", 1000.0)
        assert fallback_value == pytest.approx(5.0)
        assert fallback_source == "fallback"

    async def test_probe_success_counts_reasoning_delta(self):
        """Active probes match RouteWise real-eval TTFT semantics for reasoning models."""
        router, api_a, _api_b = _make_router_with_two_api()
        calls: list[dict[str, Any]] = []

        async def stream(messages, **params):
            calls.append({"messages": messages, "params": params})
            yield {"choices": [{"delta": {"role": "assistant", "content": ""}}]}
            yield {"choices": [{"delta": {"reasoning": "thinking"}}]}

        api_a.stream_chat_completion = stream
        router._endpoint_adapter = {"test-model:api-a": api_a}
        router._endpoint_models = {"test-model:api-a": {"test-model"}}

        results = await router.run_probe_once(endpoint_id="test-model:api-a", idle_only=False)

        assert len(results) == 1
        assert results[0].ok is True
        assert results[0].ttft_ms is not None
        assert calls == [
            {
                "messages": [{"role": "user", "content": "Write a one-sentence greeting."}],
                "params": {"max_tokens": 8, "temperature": 0},
            }
        ]

    async def test_probe_failure_records_error_penalty(self):
        """Active probe failures use the same 60s error penalty as traffic."""
        router, api_a, _api_b = _make_router_with_two_api()

        async def stream(_messages, **_params):
            raise TimeoutError("probe timed out")
            yield ""  # pragma: no cover

        api_a.stream_chat_completion = stream
        router._endpoint_adapter = {"test-model:api-a": api_a}
        router._endpoint_models = {"test-model:api-a": {"test-model"}}

        results = await router.run_probe_once(endpoint_id="test-model:api-a", idle_only=False)

        assert len(results) == 1
        assert results[0].ok is False
        assert results[0].error == "probe timed out"
        assert router._mean_ttft_sec("test-model:api-a", time.time()) == pytest.approx(60.0)

    # A catalog-`on_demand` endpoint (lazily loaded on shared GPUs) idles by
    # construction, so idle_only selects it every cycle: the probe traffic
    # itself pins the GPUs and books error penalties for the losers of the GPU
    # race. The prober must leave these endpoints alone entirely.
    async def test_probe_skips_catalog_on_demand_endpoint(self):
        """Background probing never targets an endpoint flagged on_demand."""
        router, api_a, api_b = _make_router_with_two_api()

        async def stream(_messages, **_params):
            yield {"choices": [{"delta": {"content": "x"}}]}

        api_a.stream_chat_completion = stream
        api_b.config.on_demand = True
        api_b.stream_chat_completion = AsyncMock(side_effect=AssertionError("should not probe"))
        router._endpoint_adapter = {
            "test-model:api-a": api_a,
            "test-model:api-b": api_b,
        }
        router._endpoint_models = {
            "test-model:api-a": {"test-model"},
            "test-model:api-b": {"test-model"},
        }

        results = await router.run_probe_once(idle_only=False)

        assert [result.endpoint_id for result in results] == ["test-model:api-a"]
        api_b.stream_chat_completion.assert_not_called()

    async def test_probe_cycle_without_lease_syncs_shared_samples_only(self):
        """A non-leader worker should consume DB probe samples without probing upstream."""
        router, api_a, _api_b = _make_router_with_two_api()
        api_a.stream_chat_completion = AsyncMock(side_effect=AssertionError("should not probe"))
        checked_at = dt.datetime.now(dt.UTC)
        store = MagicMock()
        store.list_routewise_probe_samples = AsyncMock(
            return_value=[
                {
                    "id": 7,
                    "model_id": "test-model",
                    "endpoint_id": "test-model:api-a",
                    "ttft_ms": 123.0,
                    "ok": True,
                    "error": None,
                    "checked_at": checked_at,
                }
            ]
        )
        store.try_acquire_routewise_probe_lease = AsyncMock(return_value=False)
        router.attach_operational_store(store)

        results = await router._run_probe_cycle()

        assert results == []
        assert router._last_probe_results == []
        assert router._latency_profiles["test-model:api-a"].sample_count(time.time()) == 1
        store.list_routewise_probe_samples.assert_awaited_once()
        query = store.list_routewise_probe_samples.await_args.kwargs
        assert query.keys() == {"since", "after_id", "limit"}
        assert (query["after_id"], query["limit"]) == (0, 10_000)
        store.try_acquire_routewise_probe_lease.assert_awaited_once()

    async def test_probe_cycle_leader_tracks_self_sample_ids(self):
        """A leader records its own probe immediately and skips DB replay of the same row."""
        router, api_a, _api_b = _make_router_with_two_api()

        async def stream(_messages, **_params):
            yield {"choices": [{"delta": {"content": "x"}}]}

        api_a.stream_chat_completion = stream
        router._endpoint_adapter = {"test-model:api-a": api_a}
        router._endpoint_models = {"test-model:api-a": {"test-model"}}
        store = MagicMock()
        store.list_routewise_probe_samples = AsyncMock(return_value=[])
        store.try_acquire_routewise_probe_lease = AsyncMock(return_value=True)
        store.insert_routewise_probe_sample = AsyncMock(return_value=9)
        router.attach_operational_store(store)

        results = await router._run_probe_cycle()

        assert len(results) == 1
        assert router._latency_profiles["test-model:api-a"].sample_count(time.time()) == 1

        store.list_routewise_probe_samples = AsyncMock(
            return_value=[
                {
                    "id": 9,
                    "model_id": "test-model",
                    "endpoint_id": "test-model:api-a",
                    "ttft_ms": results[0].ttft_ms,
                    "ok": True,
                    "error": None,
                    "checked_at": dt.datetime.now(dt.UTC),
                }
            ]
        )

        counts = await router.sync_probe_samples_once()

        assert counts["rows"] == 1
        assert counts["applied_rows"] == 0
        assert router._probe_sample_watermark_id == 9
        assert router._latency_profiles["test-model:api-a"].sample_count(time.time()) == 1

    async def test_sync_probe_samples_applies_external_rows_once(self):
        """Persisted probe samples from another worker update this worker's profile once."""
        router, _api_a, _api_b = _make_router_with_two_api()
        checked_at = dt.datetime.now(dt.UTC)
        store = MagicMock()
        store.list_routewise_probe_samples = AsyncMock(
            return_value=[
                {
                    "id": 3,
                    "model_id": "test-model",
                    "endpoint_id": "test-model:api-a",
                    "ttft_ms": 250.0,
                    "ok": True,
                    "error": None,
                    "checked_at": checked_at,
                }
            ]
        )
        router.attach_operational_store(store)

        counts = await router.sync_probe_samples_once()

        assert counts["rows"] == 1
        assert counts["applied_rows"] == 1
        assert counts["latency_events"] == 1
        assert router._probe_sample_watermark_id == 3
        assert router._mean_ttft_sec("test-model:api-a", time.time()) == pytest.approx(0.25)

    @pytest.mark.parametrize(
        ("history_sec", "live_sec", "lookback_sec"),
        [
            (86_400.0, 900.0, 86_400.0),
            (600.0, 900.0, 900.0),
            (0.0, 0.0, 1.0),
            (float("inf"), 900.0, None),
        ],
    )
    async def test_sync_probe_samples_reads_no_further_back_than_the_history_window(
        self, history_sec, live_sec, lookback_sec
    ):
        """A zero watermark does not ask for the whole table."""
        router, _api_a, _api_b = _make_router_with_two_api(
            RouteWiseConfig(
                latency_history_prior_window_sec=history_sec, latency_window_sec=live_sec
            )
        )
        store = MagicMock()
        store.list_routewise_probe_samples = AsyncMock(return_value=[])
        router.attach_operational_store(store)

        before = dt.datetime.now(dt.UTC)
        await router.sync_probe_samples_once()
        after = dt.datetime.now(dt.UTC)

        since = store.list_routewise_probe_samples.await_args.kwargs["since"]
        if lookback_sec is None:
            assert since is None
        else:
            lookback = dt.timedelta(seconds=lookback_sec)
            assert before - lookback <= since <= after - lookback

    def test_probe_rows_older_than_the_live_window_feed_only_the_prior(self):
        """Replayed next to a live sample, they would outlive the window behind it."""
        router, _api_a, _api_b = _make_router_with_two_api()
        endpoint_id = "test-model:api-a"
        now = time.time()
        profile = router._latency_profiles[endpoint_id]
        profile.record(now, 100.0)
        old = {"endpoint_id": endpoint_id, "checked_at": now - 7200.0}

        counts = router.bootstrap_from_probe_rows(
            [{**old, "ok": True, "ttft_ms": 9000.0}, {**old, "ok": False, "error": "timeout"}]
        )

        assert counts == {"rows": 2, "latency_events": 0, "latency_prior_samples": 1}
        assert profile.total_count(now) == 1
        assert profile.mean_ttft_sec(now) == pytest.approx(0.1)
        assert profile.last_event_time(now) == now
        assert router._latency_history_priors_ms[endpoint_id] == 9000.0

    def test_bootstrap_from_log_rows_warms_latency_and_envelope(self):
        """Startup history replay warms profiles with the same online semantics."""
        router, _api_a, _api_b = _make_router_with_two_api()

        counts = router.bootstrap_from_log_rows(
            [
                {
                    "timestamp": 100.0,
                    "model_id": "test-model",
                    "endpoint_id": "test-model:api-a",
                    "ttft_ms": 200,
                    "latency_ms": 500,
                    "status_code": 200,
                    "prompt_tokens": 1000,
                    "completion_tokens": 100,
                    "failed_attempts": [
                        {
                            "endpoint_id": "test-model:api-b",
                            "error_type": "timeout",
                            "error": "deadline",
                        },
                        {
                            "endpoint_id": "test-model:api-b",
                            "error_type": "timeout",
                            "error": "deadline",
                        },
                    ],
                },
                {
                    "timestamp": 101.0,
                    "model_id": "test-model",
                    "endpoint_id": "test-model:api-a",
                    "ttft_ms": None,
                    "latency_ms": 800,
                    "status_code": 500,
                    "error": "upstream failed",
                    "prompt_tokens": 1000,
                    "completion_tokens": 0,
                },
            ]
        )

        assert counts == {
            "rows": 2,
            "latency_events": 2,
            "failed_attempts": 1,
            "envelope_samples": 1,
            "latency_prior_samples": 1,
        }
        profile_a = router._latency_profiles["test-model:api-a"]
        profile_b = router._latency_profiles["test-model:api-b"]
        assert profile_a.total_count(101.0) == 2
        assert profile_a.sample_count(101.0) == 1
        assert profile_a.mean_with_errors_sec(
            101.0,
            error_penalty_ms=60_000.0,
        ) == pytest.approx(30.1)
        assert profile_b.total_count(101.0) == 1
        assert profile_b.sample_count(101.0) == 0
        assert router.envelope.sample_count("test-model", now=101.0) == 1

    def test_multi_model_layer2_isolation(self):
        """Two models sharing one RouteWiseRouter have independent LP state.

        Model A's LP solve must NOT pollute model B's LP weights, and
        model B's LP interval check must be independent of model A.
        """
        config = RouteWiseConfig(
            latency_slo_sec=2.0,
        )

        # Two models, each with two S_A endpoints.
        a1 = _make_adapter(
            provider_type="on_demand",
            prompt_price="3.0",
            completion_price="15.0",
            endpoint_id="model-a:ep1",
        )
        a2 = _make_adapter(
            provider_type="on_demand",
            prompt_price="4.0",
            completion_price="20.0",
            endpoint_id="model-a:ep2",
        )
        b1 = _make_adapter(
            provider_type="on_demand",
            prompt_price="5.0",
            completion_price="10.0",
            endpoint_id="model-b:ep1",
        )
        b2 = _make_adapter(
            provider_type="on_demand",
            prompt_price="6.0",
            completion_price="12.0",
            endpoint_id="model-b:ep2",
        )

        fr = _FakeRouteTable()
        fr.add("model-a", [(a1, 0.5), (a2, 0.5)])
        fr.add("model-b", [(b1, 0.5), (b2, 0.5)])

        router = RouteWiseRouter(route_table=fr, config=config)

        # Warm predictors for both models.
        for _ in range(25):
            router.predictor.update("model-a", prompt_tokens=0, output_tokens=500)
            router.predictor.update("model-b", prompt_tokens=0, output_tokens=500)

        # Populate latency profiles for all endpoints.
        now = time.time()
        for _ in range(10):
            router._latency_profiles["model-a:ep1"].record(now, 200.0)
            router._latency_profiles["model-a:ep2"].record(now, 300.0)
            router._latency_profiles["model-b:ep1"].record(now, 400.0)
            router._latency_profiles["model-b:ep2"].record(now, 500.0)

        # Route model A.
        sel_a = _bound_adapter(router._select_decision("model-a", {"prompt_tokens": 1000}).adapter)
        assert sel_a is not None
        assert sel_a in (a1, a2), "Model A must select from its own endpoints"

        # Route model B.
        sel_b = _bound_adapter(router._select_decision("model-b", {"prompt_tokens": 1000}).adapter)
        assert sel_b is not None
        assert sel_b in (b1, b2), "Model B must select from its own endpoints"

        # LP statuses are independent per model.
        assert router._last_lp_statuses.get("model-a") is not None
        assert router._last_lp_statuses.get("model-b") is not None

        # LP weights are independent per model.
        a_weights = router._last_lp_weights["model-a"]
        b_weights = router._last_lp_weights["model-b"]
        # A's weights must only contain A's endpoints.
        for eid in a_weights:
            assert eid.startswith("model-a:")
        # B's weights must only contain B's endpoints.
        for eid in b_weights:
            assert eid.startswith("model-b:")


class _Claimant:
    """Stands in for a router that claims a probe-concurrency limit."""


class _OverlapRecorder:
    """Counts how many tracked blocks are open at the same time."""

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0

    @contextlib.asynccontextmanager
    async def track(self):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            yield
        finally:
            self.active -= 1


async def _gate_active_in_this_loop() -> int:
    return _probe_concurrency_gate().active


def _probe_router(
    model_id: str,
    overlap: _OverlapRecorder,
    *,
    config: RouteWiseConfig | None = None,
    endpoints: int = 1,
    hold: tuple[asyncio.Event, asyncio.Event] | None = None,
) -> RouteWiseRouter:
    """A router whose probes report when each one starts and finishes."""
    adapters = {
        f"{model_id}:api-{index}": _make_adapter(
            provider_type="on_demand",
            prompt_price="3.0",
            completion_price="15.0",
            endpoint_id=f"{model_id}:api-{index}",
        )
        for index in range(endpoints)
    }
    table = _FakeRouteTable()
    table.add(model_id, [(adapter, 1.0 / endpoints) for adapter in adapters.values()])
    router = RouteWiseRouter(route_table=table, config=config or RouteWiseConfig())

    async def stream(_messages, **_params):
        async with overlap.track():
            if hold is not None:
                # Park the probe on the wire so a caller can act while it runs.
                entered, release = hold
                entered.set()
                await release.wait()
            # Hand the loop to whatever else wants to probe: without a shared
            # gate this is where a sibling's probe slips in alongside this one.
            await asyncio.sleep(0)
            yield {"choices": [{"delta": {"content": "x"}}]}

    for adapter in adapters.values():
        adapter.stream_chat_completion = stream
    router._endpoint_adapter = dict(adapters)
    router._endpoint_models = {endpoint_id: {model_id} for endpoint_id in adapters}
    return router


@pytest.fixture
def probe_limit_claims(monkeypatch):
    """Isolate the process-wide probe-limit claims from other tests.

    The claims are module state on purpose -- a cap shared by every router in
    the worker is the whole point -- so a test that asserts a limit above 1 has
    to start from an empty registry rather than inherit every router another
    test left alive.
    """
    claims: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()
    monkeypatch.setattr(routewise_router_module, "_PROBE_LIMIT_CLAIMS", claims)
    return claims


@pytest.mark.unit
@pytest.mark.usefixtures("probe_limit_claims")
class TestProbeConcurrencyGate:
    """routewise_probe_max_concurrency caps the process, not one router.

    Every RouteWise model gets its own router and its own probe loop, so a cap
    owned by a router is multiplied by the number of models. Two models sitting
    on one provider subscription then probe it at the same moment, the provider
    refuses the second with its own concurrency error, and that refusal lands on
    whatever request is in flight -- real traffic as often as the probe.
    """

    async def test_two_routers_never_probe_the_shared_provider_at_once(self):
        """The regression: sibling models must not stack probes on one subscription."""
        overlap = _OverlapRecorder()
        first = _probe_router("kimi-first", overlap)
        second = _probe_router("kimi-second", overlap)

        batches = await asyncio.gather(
            first.run_probe_once(idle_only=False),
            second.run_probe_once(idle_only=False),
        )

        assert [result.ok for batch in batches for result in batch] == [True, True]
        assert overlap.peak == 1

    async def test_gate_takes_the_lowest_limit_any_router_claims(self):
        """A model that can afford one probe holds the whole process to one."""
        gate = _ProbeConcurrencyGate()
        generous, strict = _Claimant(), _Claimant()
        _claim_probe_limit(generous, 4)
        assert gate.limit == 4
        _claim_probe_limit(strict, 1)
        assert gate.limit == 1

        entered = asyncio.Event()

        async def _second_probe() -> None:
            async with gate.slot():
                entered.set()

        # A probe for the router still configured for four queues behind the
        # one in flight: the lowest claim is what the shared gate enforces.
        async with gate.slot():
            queued = asyncio.create_task(_second_probe())
            await asyncio.sleep(0)
            assert not entered.is_set()

        await asyncio.wait_for(queued, timeout=1)
        assert entered.is_set()
        assert gate.active == 0

    async def test_a_strict_router_built_after_a_generous_one_still_caps_it(self):
        """Limits are claimed when routers are built, not when they first probe.

        A cap learned at acquisition arrives too late: the generous router's
        cycle can take every slot it wants in the window before the strict one
        first asks, and a granted slot cannot be recalled.
        """
        overlap = _OverlapRecorder()
        generous = _probe_router(
            "generous-model",
            overlap,
            config=RouteWiseConfig(routewise_probe_max_concurrency=4),
            endpoints=4,
        )
        # Built second, and it never probes in this test -- its claim alone has
        # to hold the generous router's cycle to one probe at a time. Bound to a
        # name because claims are weak: a router the registry has dropped stops
        # capping the models that are still live.
        strict = _probe_router(
            "strict-model",
            overlap,
            config=RouteWiseConfig(routewise_probe_max_concurrency=1),
        )
        assert _effective_probe_limit() == 1
        assert strict.config.routewise_probe_max_concurrency == 1

        results = await generous.run_probe_once(idle_only=False)

        assert [result.ok for result in results] == [True] * 4
        assert overlap.peak == 1

    async def test_a_limit_claimed_mid_cycle_binds_the_probes_not_yet_sent(self):
        """A router built while another is probing caps what has not gone out yet.

        Not what already has: no client-side action un-sends a request that has
        left, so the gate's guarantee is forward-looking. From the claim on, it
        grants nothing further until the overlap has drained to the new limit.
        """
        gate = _ProbeConcurrencyGate()
        generous, strict = _Claimant(), _Claimant()
        _claim_probe_limit(generous, 3)
        release = asyncio.Event()
        active_when_admitted: list[int] = []

        async def _in_flight() -> None:
            async with gate.slot():
                await release.wait()

        async def _not_yet_sent() -> None:
            async with gate.slot():
                active_when_admitted.append(gate.active)

        running = [asyncio.create_task(_in_flight()) for _ in range(3)]
        await asyncio.sleep(0)
        assert gate.active == 3

        queued = [asyncio.create_task(_not_yet_sent()) for _ in range(2)]
        await asyncio.sleep(0)
        assert active_when_admitted == []

        # The strategy change lands mid-cycle.
        _claim_probe_limit(strict, 1)
        assert gate.limit == 1

        release.set()
        await asyncio.gather(*running, *queued)

        # Each queued probe waited for the overlap to drain to the new limit
        # rather than joining it.
        assert active_when_admitted == [1, 1]
        assert gate.active == 0

    async def test_a_release_refills_every_slot_the_risen_limit_allows(self, probe_limit_claims):
        """A queued cycle takes the capacity a retired model was holding down.

        Waking exactly one waiter per release is right while the cap holds
        steady, but when a retirement raises it the whole queued batch would
        otherwise stay serialized at a limit nothing configures any more.
        """
        gate = _ProbeConcurrencyGate()
        generous, strict = _Claimant(), _Claimant()
        _claim_probe_limit(generous, 4)
        _claim_probe_limit(strict, 1)
        release = asyncio.Event()
        admitted: list[tuple[str, int]] = []

        async def _probe(name: str) -> None:
            async with gate.slot():
                admitted.append((name, gate.active))
                await release.wait()

        running = asyncio.create_task(_probe("in-flight"))
        await asyncio.sleep(0)
        queued = [asyncio.create_task(_probe(f"queued-{index}")) for index in range(3)]
        await asyncio.sleep(0)
        assert admitted == [("in-flight", 1)]

        # The limit-1 model is retired and its claim expires.
        probe_limit_claims.pop(strict)
        assert gate.limit == 4

        release.set()
        await asyncio.gather(running, *queued)

        # One release admitted all three, so the first to run finds every slot
        # taken; the count falls as each finishes on the already-set event.
        # Waking one waiter per release would have shown 1 every time.
        assert admitted[1:] == [("queued-0", 3), ("queued-1", 2), ("queued-2", 1)]
        assert gate.active == 0

    async def test_the_slot_is_free_while_the_sample_is_persisted(self):
        """The gate caps provider traffic, not the operational store.

        Held across the sample write, a store that is slow -- an exhausted pool,
        a write waiting out its command timeout -- would queue probes for every
        model in the worker with no provider call in flight at all.
        """
        overlap = _OverlapRecorder()
        first = _probe_router("first-model", overlap)
        second = _probe_router("second-model", overlap)

        persisting, finish_persist = asyncio.Event(), asyncio.Event()

        async def _slow_insert(**_kwargs):
            persisting.set()
            await finish_persist.wait()
            return 1

        store = MagicMock()
        store.insert_routewise_probe_sample = _slow_insert
        first.attach_operational_store(store)

        stuck = asyncio.create_task(first.run_probe_once(idle_only=False))
        await asyncio.wait_for(persisting.wait(), timeout=1)

        # The provider call is done, so the sibling probes now rather than
        # queueing behind a database write.
        sibling = await asyncio.wait_for(second.run_probe_once(idle_only=False), timeout=1)
        assert [result.ok for result in sibling] == [True]

        finish_persist.set()
        assert [result.ok for result in await stuck] == [True]

    async def test_stopping_a_router_mid_manual_probe_keeps_its_claim(self):
        """Retirement must not raise the cap under a probe still on the wire.

        `/probes/run` calls run_probe_once() outside the model transition lock
        and stop() cancels only the background loop, so a manual probe outlives
        the retirement. Releasing the claim there would let a sibling configured
        higher admit probes alongside it -- the collision this gate exists to
        stop. A probe holds a reference to its router, so the weak claim already
        expires at the right moment: when nothing can still be probing for it.
        """
        overlap = _OverlapRecorder()
        in_probe, holding = asyncio.Event(), asyncio.Event()
        strict = _probe_router(
            "strict-model",
            overlap,
            config=RouteWiseConfig(routewise_probe_max_concurrency=1),
            hold=(in_probe, holding),
        )
        generous = _probe_router(
            "generous-model",
            overlap,
            config=RouteWiseConfig(routewise_probe_max_concurrency=4),
        )

        manual = asyncio.create_task(strict.run_probe_once(idle_only=False))
        await asyncio.wait_for(in_probe.wait(), timeout=1)

        await strict.stop()

        assert _effective_probe_limit() == 1

        holding.set()
        assert [result.ok for result in await manual] == [True]
        assert generous.config.routewise_probe_max_concurrency == 4

    async def test_a_router_alone_with_a_generous_limit_probes_in_parallel(self):
        """The cap is still the configured number when nothing lowers it."""
        overlap = _OverlapRecorder()
        generous = _probe_router(
            "only-model",
            overlap,
            config=RouteWiseConfig(routewise_probe_max_concurrency=4),
            endpoints=4,
        )

        results = await generous.run_probe_once(idle_only=False)

        assert [result.ok for result in results] == [True] * 4
        assert overlap.peak == 4

    async def test_cancelling_a_waiting_probe_leaves_the_slot_usable(self):
        """Shutdown cancels probe tasks; a slot lost there would end probing.

        The gate lives as long as the worker, so a slot leaked by a cancelled
        probe is never recovered -- and at the default limit of 1 that silently
        stops every RouteWise model probing until a restart.
        """
        gate = _ProbeConcurrencyGate()
        released = asyncio.Event()

        async def _hold() -> None:
            async with gate.slot():
                await released.wait()

        async def _queue() -> None:
            async with gate.slot():
                pass

        holder = asyncio.create_task(_hold())
        await asyncio.sleep(0)
        waiting = asyncio.create_task(_queue())
        await asyncio.sleep(0)

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        released.set()
        await holder
        assert gate.active == 0

        async with gate.slot():
            assert gate.active == 1

    async def test_each_event_loop_gets_its_own_gate(self):
        """Gate state cannot outlive its loop: asyncio futures belong to one."""
        gate = _probe_concurrency_gate()
        assert _probe_concurrency_gate() is gate

        actives: list[int] = []
        async with gate.slot():
            assert gate.active == 1
            thread = threading.Thread(
                target=lambda: actives.append(asyncio.run(_gate_active_in_this_loop()))
            )
            thread.start()
            thread.join()

        # A fresh loop's gate carries none of this one's occupancy -- sharing
        # one would mean waiters parked on a loop that has since closed.
        assert actives == [0]


@pytest.mark.unit
class TestEnvelopeDonorBootstrap:
    """envelope_bootstrap_donor_models: donor rows seed the target's envelope."""

    def _router_with_donor_sibling(self):
        target_api = _make_adapter(
            provider_type="on_demand",
            prompt_price="1.0",
            completion_price="1.0",
            endpoint_id="target-model:api",
            model_id="target-model",
        )
        donor_api = _make_adapter(
            provider_type="on_demand",
            prompt_price="100.0",
            completion_price="100.0",
            endpoint_id="donor-model:api",
            model_id="donor-model",
        )
        fr = _FakeRouteTable()
        fr.add("target-model", [(target_api, 1.0)])
        fr.add("donor-model", [(donor_api, 1.0)])
        return RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

    def test_donor_rows_priced_with_target_routes_into_target_pool(self):
        router = self._router_with_donor_sibling()
        rows = [
            {
                "timestamp": time.time(),
                "model_id": "donor-model",
                "prompt_tokens": 1_000_000,
                "completion_tokens": 1_000_000,
            }
        ]

        counts = router.bootstrap_from_log_rows(
            rows,
            include_latency=False,
            include_envelope=True,
            envelope_model_overrides={"donor-model": "target-model"},
        )

        assert counts["envelope_samples"] == 1
        assert router.envelope.sample_count("target-model") == 1
        assert router.envelope.sample_count("donor-model") == 0
        snap = router.envelope.snapshot("target-model")
        assert snap is not None
        # Priced with target-model's $1/$1 per-M routes, not the donor's $100.
        assert snap.upper == pytest.approx(2.0)


# ---------------------------------------------------------------------------
# S_C Concurrency provider tests (PR-6)
# ---------------------------------------------------------------------------


def _make_router_with_conc_and_api(
    config: RouteWiseConfig | None = None,
    prompt_price: str = "3.0",
    completion_price: str = "15.0",
    concurrency_limit: int = 4,
) -> tuple[RouteWiseRouter, MagicMock, MagicMock]:
    """Build a RouteWiseRouter with one S_C and one S_A adapter.

    Returns:
        (router, conc_adapter, api_adapter)
    """
    if config is None:
        config = RouteWiseConfig()
    conc_adapter = _make_adapter(
        provider_type="concurrency",
        prompt_price=prompt_price,
        completion_price=completion_price,
        endpoint_id="test-model:conc-provider",
        concurrency={"limit": concurrency_limit},
    )
    api_adapter = _make_adapter(
        provider_type="on_demand",
        prompt_price=prompt_price,
        completion_price=completion_price,
        endpoint_id="test-model:api-provider",
    )
    fr = _FakeRouteTable()
    fr.add("test-model", [(conc_adapter, 0.5), (api_adapter, 0.5)])
    router = RouteWiseRouter(route_table=fr, config=config)
    return router, conc_adapter, api_adapter


def _make_router_three_tier(
    config: RouteWiseConfig | None = None,
    concurrency_limit: int = 4,
    quota_limit: int = 5000,
) -> tuple[RouteWiseRouter, MagicMock, MagicMock, MagicMock]:
    """Build a RouteWiseRouter with S_C, S_Q, and S_A adapters.

    Returns:
        (router, conc_adapter, quota_adapter, api_adapter)
    """
    if config is None:
        config = RouteWiseConfig()
    conc_adapter = _make_adapter(
        provider_type="concurrency",
        prompt_price="3.0",
        completion_price="15.0",
        endpoint_id="test-model:conc-provider",
        concurrency={"limit": concurrency_limit},
    )
    quota_adapter = _make_adapter(
        provider_type="quota",
        prompt_price="3.0",
        completion_price="15.0",
        endpoint_id="test-model:quota-provider",
        quota={"limit": quota_limit},
    )
    api_adapter = _make_adapter(
        provider_type="on_demand",
        prompt_price="3.0",
        completion_price="15.0",
        endpoint_id="test-model:api-provider",
    )
    fr = _FakeRouteTable()
    fr.add(
        "test-model",
        [
            (conc_adapter, 0.3),
            (quota_adapter, 0.3),
            (api_adapter, 0.4),
        ],
    )
    router = RouteWiseRouter(route_table=fr, config=config)
    _seed_quota_snapshots(router)
    return router, conc_adapter, quota_adapter, api_adapter


@pytest.mark.unit
class TestRouteWiseSCDecision:
    """Decision tests for S_C concurrency providers.

    That S_C is chosen while it has a free slot, and S_A once it has none, is
    asserted where the slot's lifecycle is: TestRouteWiseSCLifecycle's
    test_slot_acquired_and_released_on_success and test_no_slot_for_api_request.
    """

    def test_sc_pool_limit_rebuild_preserves_active_slots(self):
        """Changing a route limit must not reset in-flight reservations."""
        router, conc_adapter, _api_adapter = _make_router_with_conc_and_api(concurrency_limit=2)
        pool = _conc_pool(router)
        assert pool.try_acquire() is True
        assert pool.try_acquire() is True

        conc_adapter.config.concurrency = {"limit": 3}
        router._rebuild_from_route_table()

        updated_pool = _conc_pool(router)
        assert updated_pool is pool
        assert updated_pool.limit == 3
        assert updated_pool.active == 2
        assert updated_pool.available == 1
        assert updated_pool.try_acquire() is True

        conc_adapter.config.concurrency = {"limit": 2}
        router._rebuild_from_route_table()

        assert _conc_pool(router) is pool
        assert pool.limit == 2
        assert pool.active == 3
        assert pool.available == 0
        assert pool.try_acquire() is False

    def test_two_concurrency_pools_do_not_share_slots(self):
        """Each pool has its own slots; saturating one leaves the other free."""
        conc_a = _make_adapter(
            provider_type="concurrency",
            endpoint_id="test-model:conc-a",
            concurrency={"limit": 1},
        )
        conc_b = _make_adapter(
            provider_type="concurrency",
            endpoint_id="test-model:conc-b",
            concurrency={"limit": 1},
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(conc_a, 0.5), (conc_b, 0.5)])
        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

        assert len(router.concurrency_pools) == 2
        pool_a = router.concurrency_pools["test-model:test-model:conc-a"]
        pool_b = router.concurrency_pools["test-model:test-model:conc-b"]
        assert pool_a.try_acquire() is True
        assert pool_a.available == 0
        assert pool_b.available == 1

        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)
        selected = _bound_adapter(
            router._select_decision("test-model", {"prompt_tokens": 1000}).adapter
        )
        assert selected is conc_b

    def test_conflicting_shared_pool_policies_rejected(self):
        """Two routes sharing a pool id must declare identical policies."""
        conc_a = _make_adapter(
            provider_type="concurrency",
            endpoint_id="test-model:conc-a",
            concurrency={"limit": 1},
            concurrency_pool="shared-subscription",
        )
        conc_b = _make_adapter(
            provider_type="concurrency",
            endpoint_id="test-model:conc-b",
            concurrency={"limit": 2},
            concurrency_pool="shared-subscription",
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(conc_a, 0.5), (conc_b, 0.5)])
        with pytest.raises(ValueError, match="conflicting limits"):
            RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

    def test_three_tier_priority_cascade(self):
        """Full cascade: S_C -> S_Q -> S_A as resources deplete."""
        router, conc_adapter, quota_adapter, api_adapter = _make_router_three_tier(
            concurrency_limit=1, quota_limit=1
        )
        _warm_envelope(router, lower=0.0000001, upper=0.001)

        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)

        # First request: S_C (slot available).
        sel1 = _bound_adapter(
            router._select_decision("test-model", {"prompt_tokens": 1000}).adapter
        )
        assert sel1 is conc_adapter

        # S_C now full (limit=1). Second request: S_Q.
        sel2 = _bound_adapter(
            router._select_decision("test-model", {"prompt_tokens": 1000}).adapter
        )
        assert sel2 is quota_adapter

        # S_Q now exhausted (quota=1). Third request: S_A.
        sel3 = _bound_adapter(
            router._select_decision("test-model", {"prompt_tokens": 1000}).adapter
        )
        assert sel3 is api_adapter

    def test_commit_retry_keeps_resolving_until_candidate_success(self, monkeypatch):
        """Commit races remove the failed candidate and continue until success."""
        router, _conc_adapter, _quota_adapter, api_adapter = _make_router_three_tier()
        _warm_envelope(router, lower=0.001, upper=0.500)

        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)

        sampled_attempts: list[list[str]] = []
        commit_attempts: list[str] = []

        def sample_first_candidate(candidates, _solution):
            sampled_attempts.append([candidate.endpoint_id for candidate in candidates])
            return candidates[0]

        def fail_first_two_commits(candidate):
            commit_attempts.append(candidate.endpoint_id)
            if len(commit_attempts) >= 3:
                return ProviderReservation()
            return None

        monkeypatch.setattr(router, "_sample_solution", sample_first_candidate)
        monkeypatch.setattr(router, "_reserve_candidate", fail_first_two_commits)

        decision = router._select_decision(
            "test-model",
            {"prompt_tokens": 1000, "request_id": "req-commit-retry"},
        )

        assert _bound_adapter(decision.adapter) is api_adapter
        assert sampled_attempts == [
            [
                "test-model:conc-provider",
                "test-model:quota-provider",
                "test-model:api-provider",
            ],
            ["test-model:quota-provider", "test-model:api-provider"],
            ["test-model:api-provider"],
        ]
        assert commit_attempts == [
            "test-model:conc-provider",
            "test-model:quota-provider",
            "test-model:api-provider",
        ]
        meta = decision.metadata
        assert meta["selected_endpoint"] == "test-model:api-provider"
        assert meta["selected_provider_type"] == "on_demand"


@pytest.mark.unit
class TestRouteWiseSCLifecycle:
    """Async slot lifecycle tests for S_C concurrency providers."""

    @pytest.mark.parametrize(
        ("outcome", "raised"),
        [
            pytest.param(
                {"return_value": {"choices": [{"message": {"content": "ok"}}]}},
                contextlib.nullcontext(),
                id="success",
            ),
            pytest.param(
                {"side_effect": RuntimeError("provider error")},
                pytest.raises(RuntimeError, match="provider error"),
                id="provider-error",
            ),
            pytest.param(
                {"side_effect": asyncio.CancelledError()},
                pytest.raises(asyncio.CancelledError),
                id="cancelled",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_slot_acquired_and_released(self, outcome, raised):
        """The slot selection acquires is released however execution ends."""
        router, conc_adapter, _api_adapter = _make_router_with_conc_and_api()

        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)

        # Select -> acquires slot.
        decision = router._select_decision("test-model", {"prompt_tokens": 1000})
        assert _bound_adapter(decision.adapter) is conc_adapter
        assert _conc_pool(router).active == 1

        conc_adapter.reports_leg_outcomes = False
        conc_adapter.chat_completion = AsyncMock(**outcome)
        with raised:
            await router._execute_adapter(
                decision,
                "test-model",
                [{"role": "user", "content": "hi"}],
            )
        assert _conc_pool(router).active == 0

    @pytest.mark.parametrize("operation", ("chat", "stream"))
    @pytest.mark.asyncio
    async def test_slot_released_when_endpoint_resolution_raises(self, operation):
        """Capacity release still runs when endpoint metadata is malformed."""
        router, conc_adapter, _api_adapter = _make_router_with_conc_and_api()

        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)

        decision = router._select_decision("test-model", {"prompt_tokens": 1000})
        assert _bound_adapter(decision.adapter) is conc_adapter
        assert _conc_pool(router).active == 1

        with (
            patch(
                "routing.routewise.router.endpoint_id_for_adapter",
                side_effect=RuntimeError("invalid endpoint metadata"),
            ),
            pytest.raises(RuntimeError, match="invalid endpoint metadata"),
        ):
            if operation == "chat":
                await router._execute_adapter(decision, "test-model", [])
            else:
                async for _ in router._execute_stream_adapter(decision, "test-model", []):
                    pass

        assert _conc_pool(router).active == 0

    @pytest.mark.asyncio
    async def test_stream_slot_released_on_completion(self):
        """Streaming: slot released after generator exhaustion."""
        router, conc_adapter, _api_adapter = _make_router_with_conc_and_api()

        for _ in range(25):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)

        decision = router._select_decision("test-model", {"prompt_tokens": 1000})
        assert _bound_adapter(decision.adapter) is conc_adapter
        assert _conc_pool(router).active == 1

        async def _fake_stream(*args, **kwargs):
            yield {"choices": [{"delta": {"content": "hello"}}]}
            yield {"choices": [{"delta": {"content": " world"}}]}

        conc_adapter.reports_leg_outcomes = False
        conc_adapter.stream_chat_completion = _fake_stream
        chunks = []
        async for chunk in router._execute_stream_adapter(
            decision,
            "test-model",
            [{"role": "user", "content": "hi"}],
        ):
            chunks.append(chunk)
        assert len(chunks) == 2
        assert _conc_pool(router).active == 0

    def test_rebuild_releases_the_pool_captured_at_acquire_time(self):
        """A decision releases its old pool even after route state is rebuilt."""
        router, conc_adapter, _api_adapter = _make_router_with_conc_and_api(concurrency_limit=2)
        decision = router._select_decision("test-model", {"prompt_tokens": 1000})
        assert _bound_adapter(decision.adapter) is conc_adapter
        old_pool = _conc_pool(router)
        assert old_pool.active == 1

        conc_adapter.config.concurrency_pool = "replacement-pool"
        router._rebuild_from_route_table()
        replacement_pool = router.concurrency_pools["replacement-pool"]
        assert replacement_pool is not old_pool
        assert replacement_pool.try_acquire() is True
        assert replacement_pool.active == 1

        decision.release()
        decision.release()

        assert old_pool.active == 0
        assert replacement_pool.active == 1
        replacement_pool.release()

    @pytest.mark.parametrize("failure_stage", ("metadata", "hedge_plan", "hedged_adapter"))
    def test_selection_construction_failure_releases_acquired_slot(
        self,
        monkeypatch,
        failure_stage,
    ):
        """Failures after acquire cannot strand a concurrency reservation."""
        router, conc_adapter, _api_adapter = _make_router_with_conc_and_api()

        def _choose_concurrency(candidates, _solution):
            return next(candidate for candidate in candidates if candidate.adapter is conc_adapter)

        def _raise_construction_error(*args, **kwargs):
            raise RuntimeError(f"{failure_stage} construction failed")

        monkeypatch.setattr(router, "_sample_solution", _choose_concurrency)
        if failure_stage == "metadata":
            monkeypatch.setattr(router, "_decision_metadata", _raise_construction_error)
        elif failure_stage == "hedge_plan":
            monkeypatch.setattr(router, "_select_hedge_plan", _raise_construction_error)
        else:
            hedge_plan = MagicMock(checkpoints_sec=(0.01,))
            monkeypatch.setattr(router, "_select_hedge_plan", lambda **_kwargs: hedge_plan)
            monkeypatch.setattr(
                "routing.routewise.router.HedgedAdapter",
                MagicMock(side_effect=_raise_construction_error),
            )

        with pytest.raises(RuntimeError, match=f"{failure_stage} construction failed"):
            router._select_decision("test-model", {"prompt_tokens": 1000})

        assert _conc_pool(router).active == 0


# ---------------------------------------------------------------------------
# No-S_A edge case tests (codex review fix)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestRouteWiseNoApiBaseline:
    """Ensure no accounting bypass when S_A baseline is absent."""

    @pytest.mark.asyncio
    async def test_stream_close_after_routing_chunk_releases_sc_slot(self):
        """Closing before provider streaming starts must not leak the S_C slot."""
        conc = _make_adapter(
            provider_type="concurrency",
            endpoint_id="test-model:conc",
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(conc, 1.0)])

        stream_entered = False

        async def _stream(*args, **kwargs):
            nonlocal stream_entered
            stream_entered = True
            yield {"choices": [{"delta": {"content": "hi"}}]}

        conc.stream_chat_completion = _stream

        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

        stream = router.stream_chat_completion(
            "test-model",
            [{"role": "user", "content": "hi"}],
            request_id="req-close-before-provider",
        )
        first = await stream.__anext__()

        assert isinstance(first, dict)
        assert "_routing" in first
        assert stream_entered is False
        assert _conc_pool(router).active == 1

        await stream.aclose()

        assert _conc_pool(router).active == 0

    @pytest.mark.asyncio
    async def test_stream_close_after_provider_payload_releases_only_its_slot(self):
        """Closing mid-stream finalizes the inner stream and releases exactly once."""
        conc = _make_adapter(
            provider_type="concurrency",
            endpoint_id="test-model:conc",
            concurrency={"limit": 2},
        )
        conc.reports_leg_outcomes = False
        fr = _FakeRouteTable()
        fr.add("test-model", [(conc, 1.0)])
        inner_finalized = asyncio.Event()

        async def _stream(*args, **kwargs):
            try:
                yield {"choices": [{"delta": {"content": "hi"}}]}
                await asyncio.Event().wait()
            finally:
                inner_finalized.set()

        conc.stream_chat_completion = _stream
        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        pool = _conc_pool(router)
        assert pool.try_acquire() is True  # Unrelated in-flight request.

        stream = router.stream_chat_completion(
            "test-model",
            [{"role": "user", "content": "hi"}],
            request_id="req-close-after-payload",
        )
        routing = await stream.__anext__()
        payload = await stream.__anext__()
        assert isinstance(routing, dict) and "_routing" in routing
        assert isinstance(payload, dict) and payload["choices"][0]["delta"]["content"] == "hi"
        assert pool.active == 2

        await stream.aclose()
        await asyncio.wait_for(inner_finalized.wait(), timeout=1.0)
        await stream.aclose()

        assert pool.active == 1
        pool.release()
        assert pool.active == 0


# ---------------------------------------------------------------------------
# Decision metadata tests (V2 observation plumbing)
# ---------------------------------------------------------------------------


def _make_router_with_all_tiers(
    config: RouteWiseConfig | None = None,
) -> tuple[RouteWiseRouter, MagicMock, MagicMock, MagicMock]:
    """Build a RouteWiseRouter with one S_C, one S_Q, and one S_A adapter.

    Returns:
        (router, conc_adapter, quota_adapter, api_adapter)
    """
    if config is None:
        config = RouteWiseConfig()
    conc_adapter = _make_adapter(
        provider_type="concurrency",
        prompt_price="3.0",
        completion_price="15.0",
        endpoint_id="test-model:conc-provider",
    )
    quota_adapter = _make_adapter(
        provider_type="quota",
        prompt_price="3.0",
        completion_price="15.0",
        endpoint_id="test-model:quota-provider",
    )
    api_adapter = _make_adapter(
        provider_type="on_demand",
        prompt_price="3.0",
        completion_price="15.0",
        endpoint_id="test-model:api-provider",
    )
    fr = _FakeRouteTable()
    fr.add(
        "test-model",
        [(conc_adapter, 0.3), (quota_adapter, 0.3), (api_adapter, 0.4)],
    )
    router = RouteWiseRouter(route_table=fr, config=config)
    return router, conc_adapter, quota_adapter, api_adapter


@pytest.mark.unit
class TestRouteWiseDecisionMetadata:
    """Verify request-local decision metadata is merged into responses."""

    def test_sc_decision_stores_metadata(self):
        """S_C selection stores metadata with selected_provider_type='concurrency'."""
        router, conc, _quota, _api = _make_router_with_all_tiers()
        request_id = "req-test-sc"
        context = {"request_id": request_id}

        decision = router._select_decision("test-model", context)
        assert _bound_adapter(decision.adapter) is conc
        assert decision.trace.request_id == request_id

        meta = decision.metadata
        assert meta["selected_provider_type"] == "concurrency"
        assert meta["sc_committed"] is True
        assert meta["quota_committed"] == 0.0
        assert meta["hedged"] is False
        assert meta["backup_won"] is False

    def test_decision_metadata_carries_canonical_h6_fields(self):
        """Decision metadata exposes H6 canonical fields aligned with SIM/REAL.

        These land in ``api_logs.metadata["routewise"]`` so cross-source parity
        reads one field-name contract. The default config does not dispatch
        hedges, so hedge fields are disabled/None.
        """
        # The per-candidate request costs this checks against are opt-in detail.
        router, _conc, _quota, _api = _make_router_with_all_tiers(
            RouteWiseConfig(decision_metadata_candidate_detail=True)
        )
        request_id = "req-test-canonical"
        context = {"request_id": request_id}

        decision = router._select_decision("test-model", context)
        meta = decision.metadata

        assert meta["policy"] == "routewise"
        # Canonical aliases agree with the prod-native fields.
        assert meta["primary_provider_type"] == meta["selected_provider_type"]
        assert meta["primary_provider"] == meta["selected_endpoint"]
        assert meta["lp_budget_usd"] == meta["budget_usd"]
        # Hedging is not dispatched in production.
        assert meta["hedge_triggered"] is False
        assert meta["hedge_algorithm"] == "disabled"
        assert meta["hedge_schedule"] is None
        assert meta["backup_provider"] is None
        assert meta["backup_provider_type"] is None
        assert meta["hedge_winner"] is None
        assert meta["primary_routing_estimated_cost_usd"] == pytest.approx(
            meta["selected_effective_cost_usd"]
            if meta["selected_provider_type"] == "on_demand"
            else meta["candidate_request_costs_usd"][meta["selected_endpoint"]]
        )
        assert meta["backup_routing_estimated_cost_usd"] is None
        assert meta["routing_estimated_cost_usd"] == pytest.approx(
            meta["primary_routing_estimated_cost_usd"]
        )
        # lp_weights / lp_status already use canonical names.
        assert "lp_weights" in meta
        assert "lp_status" in meta

    def test_same_request_id_decisions_remain_isolated(self):
        """Repeated external ids do not alias request-local decision state."""
        concurrency = _make_adapter(
            provider_type="concurrency",
            concurrency={"limit": 2},
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(concurrency, 1.0)])
        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

        first = router._select_decision("test-model", {"request_id": "reused-id"})
        second = router._select_decision("test-model", {"request_id": "reused-id"})
        assert first is not None
        assert second is not None
        pool = _conc_pool(router)
        assert pool.active == 2
        first.metadata["backup_won"] = True
        first.trace.record_failed_attempt({"endpoint_id": "first-only"})

        assert first is not second
        assert first.metadata is not second.metadata
        assert first.trace is not second.trace
        assert second.metadata["backup_won"] is False
        assert second.trace.failed_attempts == []
        assert not hasattr(router, "_pending_decisions")
        assert not hasattr(router, "_primary_reservations")

        first.release()
        assert pool.active == 1
        second.release()
        assert pool.active == 0

    @pytest.mark.asyncio
    async def test_chat_completion_re_solves_routewise_after_provider_failure(self):
        """A failed RouteWise selection retries by re-solving, not generic on-demand fallback."""
        quota = _make_adapter(
            provider_type="quota",
            endpoint_id="test-model:quota-provider",
            quota={"limit": 10_000},
        )
        conc = _make_adapter(
            provider_type="concurrency",
            endpoint_id="test-model:conc-provider",
            concurrency={"limit": 1},
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(quota, 0.5), (conc, 0.5)])
        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())
        _seed_quota_snapshots(router)
        _warm_envelope(router, lower=0.0000001, upper=0.001)

        def _choose(candidates, _solution):
            by_id = {candidate.endpoint_id: candidate for candidate in candidates}
            return by_id.get("test-model:quota-provider") or by_id["test-model:conc-provider"]

        router._sample_solution = _choose  # type: ignore[method-assign]
        quota.chat_completion = AsyncMock(side_effect=_StatusError(429, "quota 429"))
        conc.chat_completion = AsyncMock(
            return_value={"choices": [{"message": {"content": "fallback ok"}}]}
        )

        resp = await router.chat_completion(
            "test-model",
            [{"role": "user", "content": "hi"}],
            request_id="req-policy-fallback",
        )

        assert resp["_routing"]["endpoint_id"] == "test-model:conc-provider"
        assert resp["_routing"]["fallback"] is True
        assert resp["_routing"]["fallback_policy"] == "routewise_resolve"
        assert quota.chat_completion.await_count == 1
        assert conc.chat_completion.await_count == 1

        rw = resp["_routing"]["routewise"]
        assert rw["initial_selected_endpoint"] == "test-model:quota-provider"
        assert rw["selected_endpoint"] == "test-model:conc-provider"
        assert rw["final_endpoint"] == "test-model:conc-provider"
        assert rw["fallback_policy"] == "routewise_resolve"
        assert rw["fallback_attempts"] == 1
        assert rw["failed_attempts"][0]["endpoint_id"] == "test-model:quota-provider"
        assert _quota_pool(router).remaining == 9999
        assert _conc_pool(router).active == 0

    @pytest.mark.parametrize(
        ("fallback_mode", "status", "detail"),
        [
            # A non-transient provider error surfaces directly but keeps S_Q attempts charged.
            pytest.param("policy", 400, "bad request", id="nonretryable-error"),
            # A 429 is retryable; in policy mode it would re-solve onto conc, but
            # strict mode must surface the failure and never touch the backup.
            pytest.param("strict", 429, "quota 429", id="strict-mode-retryable-error"),
        ],
    )
    @pytest.mark.asyncio
    async def test_chat_completion_does_not_resolve(self, fallback_mode, status, detail):
        quota = _make_adapter(
            provider_type="quota",
            endpoint_id="test-model:quota-provider",
            quota={"limit": 10_000},
        )
        conc = _make_adapter(
            provider_type="concurrency",
            endpoint_id="test-model:conc-provider",
            concurrency={"limit": 1},
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(quota, 0.5), (conc, 0.5)])
        router = RouteWiseRouter(
            route_table=fr,
            config=RouteWiseConfig(fallback_mode=fallback_mode),
        )
        _seed_quota_snapshots(router)
        _warm_envelope(router, lower=0.0000001, upper=0.001)

        def _choose(candidates, _solution):
            by_id = {candidate.endpoint_id: candidate for candidate in candidates}
            return by_id.get("test-model:quota-provider") or by_id["test-model:conc-provider"]

        router._sample_solution = _choose  # type: ignore[method-assign]
        quota.chat_completion = AsyncMock(side_effect=_StatusError(status, detail))
        conc.chat_completion = AsyncMock(
            return_value={"choices": [{"message": {"content": "should not run"}}]}
        )

        with pytest.raises(_StatusError, match=detail) as exc_info:
            await router.chat_completion(
                "test-model",
                [{"role": "user", "content": "hi"}],
                request_id="req-no-resolve",
            )

        assert quota.chat_completion.await_count == 1
        assert conc.chat_completion.await_count == 0
        assert _quota_pool(router).remaining == 9999

        routing = getattr(exc_info.value, "_routing", None)
        assert routing is not None
        assert routing["routewise"]["fallback_attempts"] == 0
        assert routing["routewise"]["fallback_policy"] is None

    def test_invalid_fallback_mode_rejected(self):
        """RouteWiseConfig rejects an unknown fallback_mode at construction."""
        with pytest.raises(ValueError, match="fallback_mode"):
            RouteWiseConfig(fallback_mode="bogus")  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_stream_injects_routewise_chunk(self):
        """stream_chat_completion() injects a routewise chunk before [DONE]."""
        router, quota, api = _make_router_with_quota_and_api()

        async def _fake_stream(*args, **kwargs):
            yield {"choices": [{"delta": {"content": "hi"}}]}
            yield "data: [DONE]\n\n"

        quota.stream_chat_completion = _fake_stream
        api.stream_chat_completion = _fake_stream

        chunks = []
        async for chunk in router.stream_chat_completion(
            "test-model",
            [{"role": "user", "content": "hi"}],
            request_id="req-stream-test",
        ):
            chunks.append(chunk)

        # Should have: content chunk, routewise chunk, [DONE]
        assert len(chunks) >= 2

        # Find the routewise metadata chunk
        routewise_found = False
        for c in chunks:
            if (
                isinstance(c, dict)
                and isinstance(c.get("_routing"), dict)
                and "routewise" in c["_routing"]
            ):
                assert c["_routing"]["routewise"]["selected_provider_type"] in (
                    "quota",
                    "on_demand",
                )
                routewise_found = True
                break
        assert routewise_found, "Routewise metadata chunk not found in stream"

        # [DONE] should be last
        assert chunks[-1].strip() == "data: [DONE]"

        assert not hasattr(router, "_pending_decisions")

    @pytest.mark.asyncio
    async def test_stream_does_not_fallback_after_provider_chunk(self):
        """Once a provider chunk is emitted, fallback would corrupt the SSE stream."""
        primary = _make_adapter(
            provider="primary",
            provider_type="on_demand",
            endpoint_id="test-model:primary",
        )
        backup = _make_adapter(
            provider="backup",
            provider_type="on_demand",
            endpoint_id="test-model:backup",
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(primary, 0.5), (backup, 0.5)])
        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

        async def _primary_stream(*args, **kwargs):
            yield {"choices": [{"delta": {"content": "partial"}}]}
            raise RuntimeError("primary stream failed mid-flight")

        async def _backup_stream(*args, **kwargs):
            yield {"choices": [{"delta": {"content": "backup"}}]}
            yield "data: [DONE]\n\n"

        primary.stream_chat_completion = _primary_stream
        backup.stream_chat_completion = _backup_stream

        def _choose_primary(candidates, _solution):
            return next(candidate for candidate in candidates if candidate.adapter is primary)

        router._sample_solution = _choose_primary  # type: ignore[method-assign]

        chunks: list[Any] = []
        with pytest.raises(RuntimeError, match="primary stream failed mid-flight"):
            async for chunk in router.stream_chat_completion(
                "test-model",
                [{"role": "user", "content": "hi"}],
                request_id="req-stream-no-midflight-fallback",
            ):
                chunks.append(chunk)

        contents = [
            (choice.get("delta") or {}).get("content") or ""
            for chunk in chunks
            if isinstance(chunk, dict)
            for choice in chunk.get("choices") or []
        ]
        assert any("partial" in text for text in contents)
        assert not any("backup" in text for text in contents)

    @pytest.mark.asyncio
    async def test_stream_does_not_resolve_after_nonretryable_error(self):
        """Pre-content stream 4xx errors surface directly instead of re-solving."""
        primary = _make_adapter(
            provider="primary",
            provider_type="on_demand",
            endpoint_id="test-model:primary",
        )
        backup = _make_adapter(
            provider="backup",
            provider_type="on_demand",
            endpoint_id="test-model:backup",
        )
        fr = _FakeRouteTable()
        fr.add("test-model", [(primary, 0.5), (backup, 0.5)])
        router = RouteWiseRouter(route_table=fr, config=RouteWiseConfig())

        async def _primary_stream(*args, **kwargs):
            raise _StatusError(400, "bad stream request")
            yield

        async def _backup_stream(*args, **kwargs):
            yield {"choices": [{"delta": {"content": "backup"}}]}
            yield "data: [DONE]\n\n"

        def _choose(candidates, _solution):
            by_id = {candidate.endpoint_id: candidate for candidate in candidates}
            return by_id.get("test-model:primary") or by_id["test-model:backup"]

        primary.stream_chat_completion = _primary_stream
        backup.stream_chat_completion = _backup_stream
        router._sample_solution = _choose  # type: ignore[method-assign]

        with pytest.raises(_StatusError, match="bad stream request") as exc_info:
            async for _ in router.stream_chat_completion(
                "test-model",
                [{"role": "user", "content": "hi"}],
                request_id="req-stream-nonretryable",
            ):
                pass

        routing = getattr(exc_info.value, "_routing", None)
        assert routing is not None
        assert routing["routewise"]["fallback_attempts"] == 0
        assert routing["routewise"]["fallback_policy"] is None

    @pytest.mark.asyncio
    async def test_error_does_not_create_router_global_decision_state(self):
        """Failed requests keep decision metadata local to their exception."""
        router, quota, api = _make_router_with_quota_and_api()

        # Both adapters fail
        quota.chat_completion = AsyncMock(side_effect=RuntimeError("fail"))
        api.chat_completion = AsyncMock(side_effect=RuntimeError("fail"))

        with pytest.raises(RuntimeError) as exc_info:
            await router.chat_completion(
                "test-model",
                [{"role": "user", "content": "hi"}],
                request_id="req-error-test",
            )

        assert not hasattr(router, "_pending_decisions")
        assert "routewise" in exc_info.value._routing

    @pytest.mark.asyncio
    async def test_backup_won_detected_on_config_swap(self):
        """backup_won is set when HedgedAdapter swaps config."""
        router, _quota, _api = _make_router_with_quota_and_api()

        # Create a mock HedgedAdapter that swaps config on execution
        primary_adapter = _make_adapter(
            provider="primary",
            endpoint_id="test-model:primary",
        )
        backup_adapter = _make_adapter(
            provider="backup",
            endpoint_id="test-model:backup",
        )

        # Create a real HedgedAdapter
        hedged = HedgedAdapter(
            primary=primary_adapter,
            backup=backup_adapter,
            hedge_threshold_sec=0.0,
            event_sink=router._health_registry,
        )

        request_id = "req-backup-test"
        metadata = {
            "selected_provider_type": "on_demand",
            "hedged": True,
            "backup_won": False,
            "quota_committed": 0.0,
            "sc_committed": False,
            "lp_status": None,
            "v_t": 0.01,
            "gain_c": float("-inf"),
            "gain_q": float("-inf"),
            "gain_a": 0.0,
            "theta_q": None,
            "quota_remaining": 1000,
            "sc_active": 0,
            "sc_limit": 0,
        }
        decision = _unreserved_decision(hedged, metadata=metadata)
        decision.trace.request_id = request_id

        # Simulate primary failing (slow), backup winning
        async def _slow_primary(messages, **params):
            await asyncio.sleep(10)
            return {"choices": [{"message": {"content": "primary"}}]}

        async def _fast_backup(messages, **params):
            return {"choices": [{"message": {"content": "backup"}}]}

        primary_adapter.chat_completion = _slow_primary
        backup_adapter.chat_completion = _fast_backup

        # Execute through RouteWise's _execute_adapter
        await router._execute_adapter(
            decision,
            "test-model",
            [{"role": "user", "content": "hi"}],
            request_id=request_id,
        )

        # HedgedAdapter should have swapped config -> backup won
        assert hedged.config is backup_adapter.config
        assert decision.metadata["backup_won"] is True


@pytest.mark.unit
class TestRouteWiseEnvelopeCalibration:
    """``start()`` degrades an uncalibrated quota pool that has a fallback leg,
    and only refuses to run when such a pool is the model's only route."""

    @pytest.mark.asyncio
    async def test_start_passes_when_quota_pool_has_envelope(self):
        router, _quota, _api = _make_router_with_quota_and_api()
        _warm_envelope(router, lower=0.001, upper=0.5)
        try:
            await router.start()
        finally:
            await router.stop()


class TestUpstreamPriorityIsNotPublished:
    """RouteWise leaves the upstream's own scheduling priority alone, on purpose.

    A priority ranks a request by the *un-cached* prefill it imposes, and that
    discount lives in FixedRouter's PrefillLoadTracker, which this router does
    not own or feed. Publishing the raw prompt size instead would stamp every
    warm long-context continuation as an elephant and have an sglang backend
    schedule it last and preempt it -- worse than publishing nothing, which
    leaves those models on the upstream's own default. Pinned here so the
    omission stays a decision rather than becoming a silent regression.
    """

    @pytest.mark.unit
    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ("chat", "stream"))
    async def test_dispatch_publishes_no_priority(self, operation):
        from serving.adapters import attempt_context

        seen: list[Any] = []
        adapter = _make_adapter(provider="sglang", endpoint_id="test-model:local-8003")
        adapter.reports_leg_outcomes = False

        async def _chat(messages, **params):
            seen.append(attempt_context.get_attempt_state().priority)
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

        async def _stream(messages, **params):
            seen.append(attempt_context.get_attempt_state().priority)
            yield {"choices": [{"delta": {"content": "ok"}}]}

        adapter.chat_completion = _chat
        adapter.stream_chat_completion = _stream
        router = RouteWiseRouter(config=RouteWiseConfig(db_bootstrap_enabled=False))

        messages = [{"role": "user", "content": "hi"}]
        if operation == "chat":
            await router._execute_adapter(_unreserved_decision(adapter), "test-model", messages)
        else:
            async for _chunk in router._execute_stream_adapter(
                _unreserved_decision(adapter), "test-model", messages
            ):
                pass

        # The dispatch ran (so the assertion is not vacuous) and carried no
        # priority: an sglang backend serves these at its own default.
        assert seen == [None]


@pytest.mark.unit
class TestRouteWiseEnvelopeOnTheDecisionPath:
    """The L/U snapshot is quota pricing, so on-demand-only models skip it.

    Deriving it means sorting a window of workload costs, and that window holds
    one sample per request. Paying for it on a model with no quota route bought
    three metadata fields nothing reads back.
    """

    def test_on_demand_only_model_does_not_snapshot_the_envelope(self):
        router, _api_a, _api_b = _make_router_with_two_api()
        assert router._quota_bearing_models == set()
        for _ in range(5):
            router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)
        router.envelope.snapshot = MagicMock(side_effect=AssertionError("snapshot taken"))

        decision = router._select_decision("test-model", {"prompt_tokens": 1000})

        assert decision is not None
        router.envelope.snapshot.assert_not_called()


@pytest.mark.unit
class TestRouteWiseDecisionMetadataCandidateDetail:
    def test_candidate_detail_is_absent_by_default(self):
        router, _conc, _quota, _api = _make_router_with_all_tiers()

        meta = router._select_decision("test-model", {"request_id": "req-lean"}).metadata

        for key in (
            "candidate_request_costs_usd",
            "candidate_cost_reasons",
            "candidate_quota_used_fraction",
        ):
            assert key not in meta
        # The fields the console and the decisions panel read stay put.
        for key in (
            "candidate_costs_usd",
            "candidate_mean_ttft_sec",
            "candidate_mean_ttft_sources",
            "candidate_provider_types",
            "candidate_quota_remaining",
            "lp_weights",
            "lp_status",
        ):
            assert key in meta


@pytest.mark.unit
@pytest.mark.asyncio
async def test_start_reports_whether_this_call_activated_the_router():
    """``start()`` answers "did I start it", which is what a wrapper needs.

    A wrapper that treats an idempotent start as ownership would later cancel
    background work the composition root owns, so the first call reports True
    and any later call against a running router reports False.
    """
    router, _quota, _api = _make_router_with_quota_and_api()

    try:
        assert await router.start() is True
        assert await router.start() is False
    finally:
        await router.stop()

    assert await router.start() is True
    await router.stop()


@pytest.mark.unit
class TestWithdrawnPrefillLoadRouting:
    """Prefill-load-aware RouteWise routing (#1419) was withdrawn.

    A registry written for it still sets its keys. They must keep starting the
    gateway and must not bring the backlog penalty back: requests already in
    flight on an endpoint do not change how the next request is routed or
    hedged.
    """

    _RETIRED: ClassVar[dict[str, Any]] = {
        "prefill_load_routing_enabled": True,
        "prefill_load_scale_ms_per_1k": 1_000_000.0,
        "prefill_load_max_penalty_ms": 1_000_000_000.0,
    }

    @staticmethod
    def _router(extra: dict[str, Any]) -> tuple[RouteWiseRouter, MagicMock, MagicMock]:
        from routing.strategies import build_router

        fast = _make_adapter(
            prompt_price="3.0", completion_price="15.0", endpoint_id="test-model:fast"
        )
        slow = _make_adapter(
            prompt_price="4.0", completion_price="20.0", endpoint_id="test-model:slow"
        )
        table = _FakeRouteTable()
        table.add("test-model", [(fast, 0.5), (slow, 0.5)])
        router = build_router(
            "routewise",
            {
                "db_bootstrap_enabled": False,
                "random_seed": 0,
                "latency_hedge_mode": "probability_target",
                "latency_slo_sec": 2.0,
                **extra,
            },
        )
        router.attach_route_table(table)
        now = time.time()
        # The fast primary almost always answers by 1s, so a hedge is only
        # worth it if the backup can cover the rare slow tail.
        for latency_ms in [1000.0] * 99 + [10_000.0]:
            router._latency_profiles["test-model:fast"].record(now, latency_ms)
        for latency_ms in [100.0, 10_000.0] * 50:
            router._latency_profiles["test-model:slow"].record(now, latency_ms)
        return router, fast, slow

    @staticmethod
    def _routing_view(router: RouteWiseRouter) -> tuple[dict[str, float], str | None, float | None]:
        decision = router._select_decision("test-model", {"prompt_tokens": 1000})
        assert decision is not None
        try:
            weights = dict(decision.metadata["lp_weights"])
            # Off-schedule elapsed time: evaluate this one moment, no deferral.
            dispatch = decision.adapter.checkpoint_backup_selector(0.501, time.time())
            if dispatch is None:
                return weights, None, None
            try:
                return (
                    weights,
                    _bound_adapter(dispatch.backup).config.endpoint_id,
                    dispatch.success_probability,
                )
            finally:
                dispatch.release()
        finally:
            decision.release()

    @pytest.mark.asyncio
    async def test_in_flight_prompts_do_not_move_selection_or_hedge_choice(self):
        baseline, _fast, _slow = self._router({})
        expected = self._routing_view(baseline)
        assert expected[1] == "test-model:slow"  # the hedge is real, not vacuous

        router, fast, slow = self._router(self._RETIRED)
        release = asyncio.Event()
        in_flight = 0
        all_in_flight = asyncio.Event()

        async def _held(messages, **params):
            nonlocal in_flight
            in_flight += 1
            if in_flight == 3:
                all_in_flight.set()
            await release.wait()
            return {"choices": [{"message": {"content": "ok"}}]}

        fast.chat_completion = _held
        slow.chat_completion = _held
        long_prompt = [{"role": "user", "content": "hello " * 2000}]
        tasks = [
            asyncio.create_task(router.chat_completion("test-model", long_prompt)) for _ in range(3)
        ]
        try:
            await asyncio.wait_for(all_in_flight.wait(), timeout=2.0)
            assert self._routing_view(router) == expected
        finally:
            release.set()
            await asyncio.gather(*tasks)

    def test_retired_params_still_validate_and_warn_once(self, caplog, monkeypatch):
        from routing.strategies import routewise as routewise_strategy, validate_router_config

        monkeypatch.setattr(routewise_strategy, "_warned_retired_params", set())
        with caplog.at_level(logging.WARNING):
            validate_router_config("routewise", dict(self._RETIRED))
            validate_router_config("routewise", {"prefill_load_routing_enabled": "not-a-bool"})
        warnings = [
            r for r in caplog.records if "retired RouteWise router_params" in r.getMessage()
        ]
        assert len(warnings) == 1
        # Only the withdrawn keys are tolerated; a near-miss is still a typo.
        with pytest.raises(ValueError, match="prefill_load_routing_enable"):
            validate_router_config("routewise", {"prefill_load_routing_enable": True})


@pytest.mark.unit
class TestRetiredPrefixCacheCostAdjustment:
    """Gateway-side RouteWise prefix-cache cost estimation was removed.

    Stored catalogs that still set ``prefix_cache_cost_adjustment_enabled`` must
    keep booting cleanly, and route-time on-demand pricing stays at cold input
    cost (``n_cache = 0``) across repeated multi-turn sessions.
    """

    def test_retired_param_validates_and_warns_once_for_routewise_and_nimbus(
        self, caplog, monkeypatch
    ):
        from routing.strategies import routewise as routewise_strategy, validate_router_config

        monkeypatch.setattr(routewise_strategy, "_warned_retired_params", set())
        with caplog.at_level(logging.WARNING):
            validate_router_config("routewise", {"prefix_cache_cost_adjustment_enabled": True})
            validate_router_config("routewise", {"prefix_cache_cost_adjustment_enabled": False})
            validate_router_config(
                "nimbus",
                {
                    "cloud_ttft": {"fixed_ms": 200.0, "per_input_token_ms": 0.05},
                    "routewise": {"prefix_cache_cost_adjustment_enabled": True},
                },
            )
        warnings = [
            r
            for r in caplog.records
            if "prefix_cache_cost_adjustment_enabled" in r.getMessage()
            and "retired RouteWise router_params" in r.getMessage()
        ]
        assert len(warnings) == 1
        with pytest.raises(ValueError, match="prefix_cache_cost_adjustment_enable"):
            validate_router_config("routewise", {"prefix_cache_cost_adjustment_enable": True})

    def test_nimbus_build_router_with_retired_param_constructs_cloud_routewise(self):
        from routing.routers import FixedRouter
        from routing.strategies import build_router
        from serving.adapters.base import ModelConfig

        local = MagicMock()
        local.config = ModelConfig(
            id="test-model",
            name="test-model",
            provider="local",
            base_url="http://localhost:18000/v1",
            endpoint_id="test-model:local-18000",
            admission="nimbus",
            deployment_type="self_hosted",
            admission_lease_socket="/run/nimbus/test.sock",
        )
        cloud = MagicMock()
        cloud.config = ModelConfig(
            id="test-model",
            name="test-model",
            provider="cloud",
            base_url="https://cloud.example/v1",
            endpoint_id="test-model:cloud-api",
            pricing={"prompt": "0.50", "completion": "1.50"},
        )
        fixed = FixedRouter()
        fixed.register_route("test-model", [(local, 1.0), (cloud, 1.0)])
        cloud_ttft = {"fixed_ms": 200.0, "per_input_token_ms": 0.05}

        retired_nimbus = build_router(
            "nimbus",
            {
                "cloud_ttft": cloud_ttft,
                "routewise": {"prefix_cache_cost_adjustment_enabled": True},
            },
        )
        retired_nimbus.attach_route_table(fixed, model_scope={"test-model"})
        assert isinstance(retired_nimbus.cloud_routewise_router, RouteWiseRouter)
        assert not hasattr(
            retired_nimbus.cloud_routewise_router.config,
            "prefix_cache_cost_adjustment_enabled",
        )

        # Keep empty mapping vs omitted semantics pinned alongside retired-key cleanup.
        default_rw_nimbus = build_router("nimbus", {"cloud_ttft": cloud_ttft, "routewise": {}})
        default_rw_nimbus.attach_route_table(fixed, model_scope={"test-model"})
        assert isinstance(default_rw_nimbus.cloud_routewise_router, RouteWiseRouter)

        fixed_cloud_nimbus = build_router("nimbus", {"cloud_ttft": cloud_ttft})
        fixed_cloud_nimbus.attach_route_table(fixed, model_scope={"test-model"})
        assert fixed_cloud_nimbus.cloud_routewise_router is None

    @pytest.mark.asyncio
    async def test_multi_turn_session_uses_cold_input_pricing_even_when_retired_flag_set(self):
        from routing.protocols import RoutingRequestOptions
        from routing.strategies import build_router

        cheap = _make_adapter(
            prompt_price="0.30",
            completion_price="1.00",
            endpoint_id="test-model:cheap",
        )
        cheap.config.pricing["input_cache_reads"] = "0.10"
        dear = _make_adapter(
            prompt_price="0.60",
            completion_price="1.00",
            endpoint_id="test-model:dear",
        )
        dear.config.pricing["input_cache_reads"] = "0.36"

        async def _ok(messages, **params):
            return {"choices": [{"message": {"content": "ok"}}]}

        cheap.chat_completion = _ok
        dear.chat_completion = _ok

        table = _FakeRouteTable()
        table.add("test-model", [(cheap, 0.5), (dear, 0.5)])
        router = build_router(
            "routewise",
            {
                "budget_alpha": 0.0,
                "db_bootstrap_enabled": False,
                "decision_metadata_candidate_detail": True,
                "random_seed": 7,
                "prefix_cache_cost_adjustment_enabled": True,
            },
        )
        router.attach_route_table(table)
        now = time.time()
        for _ in range(5):
            router._latency_profiles["test-model:cheap"].record(now, 300.0)
            router._latency_profiles["test-model:dear"].record(now, 100.0)

        long_prefix = [{"role": "user", "content": "中文测试前缀内容 " * 600}]
        # Turn 1 explicitly runs on the dearer endpoint and records its
        # success, which under the removed prefix-cache estimator warmed
        # ``dear`` and discounted its Turn 2 effective cost to $0.
        first = await router.chat_completion(
            "test-model",
            long_prefix,
            routing_options=RoutingRequestOptions(
                preferred_endpoint_id="test-model:dear",
                require_target=True,
                affinity_key="user-1",
            ),
            session_id="sess-1",
            request_id="req-1",
        )
        assert first["_routing"]["routewise"]["selected_endpoint"] == "test-model:dear"
        router.record_observation(
            RoutingObservation(
                model_id="test-model",
                endpoint_id="test-model:dear",
                ttft_ms=100.0,
                total_latency_ms=200.0,
                token_count=100,
                prompt_tokens=3000,
                completion_tokens=100,
                success=True,
                request_id="req-1",
            )
        )
        # Turn 2 lets the LP choose freely: even though dear's cached rate
        # ($0.36/M) exceeds cheap's cold rate ($0.30/M), the removed estimator
        # misrouted here; cold pricing must keep selecting cheap.
        second = await router.chat_completion(
            "test-model",
            [*long_prefix, {"role": "user", "content": "追问一句"}],
            routing_options=RoutingRequestOptions(affinity_key="user-1"),
            session_id="sess-1",
            request_id="req-2",
        )

        meta = second["_routing"]["routewise"]
        assert meta["selected_endpoint"] == "test-model:cheap"
        assert meta["candidate_costs_usd"]["test-model:dear"] == pytest.approx(
            meta["candidate_request_costs_usd"]["test-model:dear"]
        )
        assert (
            meta["candidate_costs_usd"]["test-model:cheap"]
            < meta["candidate_costs_usd"]["test-model:dear"]
        )
        assert meta["candidate_cost_reasons"] == {
            "test-model:cheap": "cold_api_cost",
            "test-model:dear": "cold_api_cost",
        }
        assert "candidate_prefix_cache_discounts_usd" not in meta
        assert "candidate_prefix_cache_expected_tokens" not in meta

    @pytest.mark.asyncio
    async def test_stream_cancellation_and_fallback_work_without_prefix_cache_state(self):
        import aiohttp

        primary = _make_adapter(
            prompt_price="0.20", completion_price="1.00", endpoint_id="test-model:p1"
        )
        backup = _make_adapter(
            prompt_price="0.50", completion_price="1.00", endpoint_id="test-model:p2"
        )

        primary_calls = 0
        backup_calls = 0

        async def _fail_stream(messages, **params):
            nonlocal primary_calls
            primary_calls += 1
            raise aiohttp.ClientConnectionError("upstream reset")
            yield ""  # pragma: no cover

        async def _ok_stream(messages, **params):
            nonlocal backup_calls
            backup_calls += 1
            yield {"choices": [{"delta": {"content": "hi"}}]}
            yield {"choices": [{"delta": {"content": " there"}}]}
            yield "data: [DONE]\n\n"

        primary.stream_chat_completion = _fail_stream
        backup.stream_chat_completion = _ok_stream

        table = _FakeRouteTable()
        table.add("test-model", [(primary, 0.5), (backup, 0.5)])
        router = RouteWiseRouter(
            route_table=table,
            config=RouteWiseConfig(budget_alpha=0.0, random_seed=0, fallback_mode="policy"),
        )
        now = time.time()
        for _ in range(5):
            router._latency_profiles["test-model:p1"].record(now, 200.0)
            router._latency_profiles["test-model:p2"].record(now, 200.0)

        # Fallback: primary is tried first, fails, and backup completes the stream.
        chunks = [
            chunk
            async for chunk in router.stream_chat_completion(
                "test-model", [{"role": "user", "content": "hello"}], session_id="s1"
            )
        ]
        assert (primary_calls, backup_calls) == (1, 1)
        contents = [
            (choice.get("delta") or {}).get("content") or ""
            for chunk in chunks
            if isinstance(chunk, dict)
            for choice in chunk.get("choices") or []
        ]
        assert "hi" in contents
        assert " there" in contents
        routing_frames = [
            chunk["_routing"] for chunk in chunks if isinstance(chunk, dict) and "_routing" in chunk
        ]
        assert routing_frames[-1]["fallback"] is True
        assert routing_frames[-1]["failed_attempts"][0]["endpoint_id"] == "test-model:p1"

        # Early caller cancellation after an upstream content chunk closes the upstream stream.
        upstream_started = asyncio.Event()
        upstream_closed = asyncio.Event()

        async def _slow_stream(messages, **params):
            upstream_started.set()
            try:
                yield {"choices": [{"delta": {"content": "first-token"}}]}
                await asyncio.Event().wait()
            finally:
                upstream_closed.set()

        primary.stream_chat_completion = _slow_stream
        gen = router.stream_chat_completion(
            "test-model", [{"role": "user", "content": "cancel me"}], session_id="s1"
        )
        lead_chunk = await gen.__anext__()
        assert isinstance(lead_chunk, dict) and "_routing" in lead_chunk
        payload_chunk = await gen.__anext__()
        assert (
            isinstance(payload_chunk, dict)
            and payload_chunk["choices"][0]["delta"]["content"] == "first-token"
        )
        assert upstream_started.is_set()
        await gen.aclose()
        await asyncio.wait_for(upstream_closed.wait(), timeout=1.0)

        # Hot route-table refresh remains clean.
        router.refresh_route_table()
        assert set(router._latency_profiles) == {"test-model:p1", "test-model:p2"}
