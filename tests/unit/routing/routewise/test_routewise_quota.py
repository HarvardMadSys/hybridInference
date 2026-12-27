"""Tests for RouteWise quota: policies, pools, and the provider snapshot store."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import pytest

from routing.routewise.candidates import QuotaPolicy, QuotaSource
from routing.routewise.quota import (
    ProviderQuotaReport,
    ProviderQuotaSnapshotStore,
    QuotaPool,
    QuotaUsageWindow,
)
from serving.admin import provider_quotas
from serving.schemas_admin import ProviderQuotaResult, ProviderQuotaUsage


def _policy(limit: int) -> QuotaPolicy:
    return QuotaPolicy.from_raw({"limit": limit}, context="test.quota")


@pytest.mark.unit
class TestQuotaPolicyParsing:
    @pytest.mark.parametrize(
        ("raw", "error"),
        [
            pytest.param({"limit": 0}, "limit", id="limit-not-positive"),
            pytest.param({"limit": "5000"}, "limit", id="limit-not-an-int"),
            pytest.param({"limit": 10, "monthly_fee": 20.0}, "unknown keys", id="unknown-key"),
        ],
    )
    def test_invalid_policy_is_rejected(self, raw, error):
        with pytest.raises(ValueError, match=error):
            QuotaPolicy.from_raw(raw, context="t")


@dataclass
class _StubSnapshot:
    limit: float
    remaining: int
    used_fraction: float


class _StubSnapshotStore:
    def __init__(self) -> None:
        self.snapshots: dict[QuotaSource, _StubSnapshot] = {}
        self.consumed: list[QuotaSource] = []
        self.consume_result = True

    def get(self, source: QuotaSource) -> _StubSnapshot | None:
        return self.snapshots.get(source)

    def consume(self, source: QuotaSource) -> bool:
        self.consumed.append(source)
        return self.consume_result


@pytest.mark.unit
class TestQuotaPool:
    def _source(self) -> QuotaSource:
        return QuotaSource(provider="chutes", usage_label="Daily requests", unit="requests")

    def test_not_ready_before_first_snapshot(self):
        store = _StubSnapshotStore()
        pool = QuotaPool(store, self._source(), policy=_policy(5000))
        assert pool.ready is False
        assert pool.remaining == 0
        assert pool.used_fraction == 1.0

    def test_reads_snapshot_state(self):
        store = _StubSnapshotStore()
        source = self._source()
        store.snapshots[source] = _StubSnapshot(limit=5000, remaining=1200, used_fraction=0.76)
        pool = QuotaPool(store, source, policy=_policy(5000))
        assert pool.ready is True
        assert pool.remaining == 1200
        assert pool.used_fraction == pytest.approx(0.76)
        assert pool.limit == 5000

    def test_consume_delegates_to_store(self):
        store = _StubSnapshotStore()
        source = self._source()
        store.snapshots[source] = _StubSnapshot(limit=5000, remaining=10, used_fraction=0.99)
        pool = QuotaPool(store, source, policy=_policy(5000))
        assert pool.consume() is True
        assert store.consumed == [source]
        store.consume_result = False
        assert pool.consume() is False

    def test_provider_limit_wins_and_mismatch_warns_once(self, caplog):
        store = _StubSnapshotStore()
        source = self._source()
        store.snapshots[source] = _StubSnapshot(limit=4000, remaining=100, used_fraction=0.97)
        pool = QuotaPool(store, source, policy=_policy(5000))
        with caplog.at_level("WARNING"):
            assert pool.limit == 4000
            assert pool.limit == 4000
        assert sum("provider reports limit" in r.message for r in caplog.records) == 1


# ---------------------------------------------------------------------------
# ProviderQuotaSnapshotStore (refresh / optimistic increments)
# ---------------------------------------------------------------------------


def _store_source() -> QuotaSource:
    return QuotaSource(provider="chutes", usage_label="Daily requests", unit="requests")


def _result(
    *,
    used: float,
    limit: float,
    label: str = "Daily requests",
    unit: str = "requests",
) -> ProviderQuotaResult:
    return ProviderQuotaResult(
        name="chutes",
        display_name="Chutes",
        key_configured=True,
        key_masked="***",
        fetched_at=datetime.now(UTC),
        ok=True,
        error=None,
        usages=[
            ProviderQuotaUsage(
                label=label,
                used=used,
                limit=limit,
                unit=unit,
                reset_at=None,
            )
        ],
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_refresh_get_and_consume_snapshot() -> None:
    async def fetch_chutes() -> list[ProviderQuotaResult]:
        return [_result(used=10.0, limit=100.0)]

    store = ProviderQuotaSnapshotStore(fetchers={"chutes": fetch_chutes})
    source = _store_source()

    assert store.get(source) is None

    await store.refresh_once([source])
    snapshot = store.get(source)
    assert snapshot is not None
    assert snapshot.used == 10.0
    assert snapshot.limit == 100.0
    assert snapshot.remaining == 90
    assert snapshot.used_fraction == pytest.approx(0.10)

    assert store.consume(source) is True
    after_consume = store.get(source)
    assert after_consume is not None
    assert after_consume.remaining == 89
    assert after_consume.used_fraction == pytest.approx(0.11)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_local_fallback_snapshot_skips_provider_refresh_and_preserves_increment() -> None:
    fetch_calls = 0

    async def fetch_chutes() -> list[ProviderQuotaResult]:
        nonlocal fetch_calls
        fetch_calls += 1
        return [_result(used=40.0, limit=100.0)]

    store = ProviderQuotaSnapshotStore(fetchers={"chutes": fetch_chutes})
    source = _store_source()

    store.configure_local_fallbacks({source: 5000})
    assert store.consume(source) is True
    assert store.get(source).remaining == 4999

    await store.refresh_once([source])

    assert fetch_calls == 0
    assert store.get(source).remaining == 4999

    store.configure_local_fallbacks({source: 5000})
    assert store.get(source).remaining == 4999

    store.configure_local_fallbacks({source: 8000})
    assert store.get(source).remaining == 7999

    store.configure_local_fallbacks({})
    assert store.get(source) is None


@pytest.mark.unit
def test_local_fallback_resets_at_server_local_midnight() -> None:
    store = ProviderQuotaSnapshotStore(fetchers={})
    source = _store_source()

    store.configure_local_fallbacks({source: 2})
    assert store.consume(source) is True
    assert store.consume(source) is True
    assert store.get(source).remaining == 0

    expired = datetime.now().astimezone() - timedelta(seconds=1)
    store._snapshots[source] = replace(store._snapshots[source], reset_at=expired)

    snapshot = store.get(source)
    assert snapshot is not None
    assert snapshot.remaining == 2
    assert snapshot.local_increment == 0
    assert snapshot.reset_at is not None
    assert snapshot.reset_at > datetime.now().astimezone()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_refresh_resets_local_increment_to_provider_truth() -> None:
    calls = 0

    async def fetch_chutes() -> list[ProviderQuotaResult]:
        nonlocal calls
        calls += 1
        return [_result(used=10.0 if calls == 1 else 20.0, limit=100.0)]

    store = ProviderQuotaSnapshotStore(fetchers={"chutes": fetch_chutes})
    source = _store_source()

    await store.refresh_once([source])
    assert store.consume(source) is True
    assert store.get(source).remaining == 89

    await store.refresh_once([source])
    snapshot = store.get(source)
    assert snapshot is not None
    assert snapshot.remaining == 80
    assert snapshot.local_increment == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_missing_matching_usage_leaves_snapshot_absent() -> None:
    async def fetch_chutes() -> list[ProviderQuotaResult]:
        return [_result(used=5.0, limit=10.0, label="Monthly", unit="USD")]

    store = ProviderQuotaSnapshotStore(fetchers={"chutes": fetch_chutes})
    source = _store_source()

    await store.refresh_once([source])

    assert store.get(source) is None
    assert store.consume(source) is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_exhausted_snapshot_cannot_be_consumed() -> None:
    async def fetch_chutes() -> list[ProviderQuotaResult]:
        return [_result(used=99.0, limit=100.0)]

    store = ProviderQuotaSnapshotStore(fetchers={"chutes": fetch_chutes})
    source = _store_source()

    await store.refresh_once([source])

    assert store.consume(source) is True
    assert store.consume(source) is False
    assert store.get(source).remaining == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_refresh_with_provider_quota_report_and_resolver() -> None:
    reset_at = datetime(2026, 12, 26, 0, 0, tzinfo=UTC)
    registered: dict[str, object] = {}

    async def fetch_chutes() -> list[ProviderQuotaReport]:
        return [
            ProviderQuotaReport(
                name="chutes",
                ok=True,
                usages=(
                    QuotaUsageWindow(
                        label="Daily requests",
                        unit="requests",
                        used=25.0,
                        limit=200.0,
                        reset_at=reset_at,
                    ),
                ),
            )
        ]

    store = ProviderQuotaSnapshotStore(resolver=lambda provider: registered.get(provider))
    source = _store_source()

    await store.refresh_once([source])
    assert store.get(source) is None

    registered["chutes"] = fetch_chutes
    await store.refresh_once([source])
    snapshot = store.get(source)
    assert snapshot is not None
    assert snapshot.used == 25.0
    assert snapshot.limit == 200.0
    assert snapshot.remaining == 175
    assert snapshot.reset_at == reset_at


@pytest.mark.unit
def test_store_without_resolver_or_fetchers_returns_no_fetcher() -> None:
    store = ProviderQuotaSnapshotStore()
    assert store._fetcher_for("chutes") is None


@pytest.mark.unit
def test_explicit_fetchers_take_precedence_over_resolver() -> None:
    async def explicit() -> list[ProviderQuotaReport]:
        return []

    async def from_resolver() -> list[ProviderQuotaReport]:
        return []

    store = ProviderQuotaSnapshotStore(
        fetchers={"chutes": explicit},
        resolver=lambda _provider: from_resolver,
    )
    assert store._fetcher_for("chutes") is explicit
    assert store._fetcher_for("other") is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_resolve_serving_quota_fetcher_adapts_admin_results() -> None:
    reset_at = datetime(2026, 12, 26, 0, 0, tzinfo=UTC)
    calls: list[tuple[object, object]] = []

    async def admin_fetch(operational_store=None, services=None) -> list[ProviderQuotaResult]:
        calls.append((operational_store, services))
        return [
            ProviderQuotaResult(
                name="chutes",
                display_name="Chutes",
                key_configured=True,
                key_masked="***",
                fetched_at=datetime.now(UTC),
                ok=True,
                error=None,
                usages=[
                    ProviderQuotaUsage(
                        label="Daily requests",
                        used=12.0,
                        limit=100.0,
                        unit="requests",
                        reset_at=reset_at,
                    )
                ],
            )
        ]

    provider_quotas.reset_quota_fetchers()
    try:
        assert provider_quotas.resolve_serving_quota_fetcher("chutes") is None

        provider_quotas.register_quota_fetcher("chutes", "Chutes", admin_fetch)
        fetcher = provider_quotas.resolve_serving_quota_fetcher("chutes")
        assert fetcher is not None

        reports = await fetcher()
        assert calls == [(None, None)]
        assert reports == [
            ProviderQuotaReport(
                name="chutes",
                ok=True,
                usages=(
                    QuotaUsageWindow(
                        label="Daily requests",
                        unit="requests",
                        used=12.0,
                        limit=100.0,
                        reset_at=reset_at,
                    ),
                ),
            )
        ]

        store = ProviderQuotaSnapshotStore(resolver=provider_quotas.resolve_serving_quota_fetcher)
        await store.refresh_once([_store_source()])
        snapshot = store.get(_store_source())
        assert snapshot is not None
        assert snapshot.used == 12.0
        assert snapshot.limit == 100.0
        assert snapshot.reset_at == reset_at
    finally:
        provider_quotas.reset_quota_fetchers()


@pytest.mark.unit
def test_quota_fetcher_resolver_threads_through_build_router() -> None:
    from routing.dependencies import RouterBuildDependencies
    from routing.endpoint_health import EndpointHealthRegistry
    from routing.strategies import build_router

    def resolver(_provider: str):
        return None

    deps = RouterBuildDependencies(
        health_registry=EndpointHealthRegistry(),
        quota_fetcher_resolver=resolver,
    )
    rw = build_router("routewise", {}, dependencies=deps)
    assert rw.quota_snapshots._resolver is resolver

    nimbus = build_router(
        "nimbus",
        {"cloud_ttft": {"fixed_ms": 100.0, "per_input_token_ms": 0.1}, "routewise": {}},
        dependencies=deps,
    )
    assert nimbus._quota_fetcher_resolver is resolver


@pytest.mark.unit
@pytest.mark.asyncio
async def test_quota_report_protocol_accepts_both_routing_and_serving_models() -> None:
    from routing.routewise.quota import QuotaFetcher, QuotaReportLike

    reset_at = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    routing_report = ProviderQuotaReport(
        name="chutes",
        ok=True,
        usages=(
            QuotaUsageWindow(
                label="Daily requests",
                unit="requests",
                used=5.0,
                limit=100.0,
                reset_at=reset_at,
            ),
        ),
    )
    serving_report = ProviderQuotaResult(
        name="chutes",
        display_name="Chutes",
        key_configured=True,
        ok=True,
        usages=[
            ProviderQuotaUsage(
                label="Daily requests",
                unit="requests",
                used=15.0,
                limit=100.0,
                reset_at=reset_at,
            )
        ],
    )
    r1: QuotaReportLike = routing_report
    r2: QuotaReportLike = serving_report
    assert r1.name == "chutes" and r2.name == "chutes"

    async def fetch_routing() -> list[ProviderQuotaReport]:
        return [routing_report]

    async def fetch_serving() -> list[ProviderQuotaResult]:
        return [serving_report]

    f1: QuotaFetcher = fetch_routing
    f2: QuotaFetcher = fetch_serving

    store1 = ProviderQuotaSnapshotStore(fetchers={"chutes": f1})
    await store1.refresh_once([_store_source()])
    snap1 = store1.get(_store_source())
    assert snap1 is not None and snap1.used == 5.0

    store2 = ProviderQuotaSnapshotStore(fetchers={"chutes": f2})
    await store2.refresh_once([_store_source()])
    snap2 = store2.get(_store_source())
    assert snap2 is not None and snap2.used == 15.0
