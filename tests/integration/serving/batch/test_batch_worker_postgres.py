"""Batch inference end to end against Postgres: store, per-model caps and two workers.

Only the upstream is stubbed (an adapter behind a real ``FixedRouter``). The rest
is the code production runs: claiming, re-authenticating the owner from the
stored key against the real ``api_keys`` and ``users`` rows, the owner's
batch quota slot, the chat-completions handler, cost accounting into
``user_daily_cost``, and the batch's settlement. Two schedulers sharing one
database stand for two gateway processes.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from fastapi import FastAPI

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig, UsageInfo
from serving.batch.model_limits import BatchModelLimits
from serving.batch.scheduler import BatchScheduler, SchedulerTimings
from serving.servers.concurrency import UserConcurrencyLimiter, static_limits_provider
from serving.servers.deps import AppServices
from serving.storage.batch_store import BatchStore
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import batch_results, postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

# $1 per 1M prompt tokens and $2 per 1M completion tokens: each stubbed answer
# (100 prompt + 50 completion tokens) costs $0.0002.
_PRICING = {
    "prompt": "1",
    "completion": "2",
    "input_cache_reads": "0",
    "input_cache_writes": "0",
    "image": "0",
    "request": "0",
}
_ITEM_COST = 0.0002

_TIMINGS = SchedulerTimings(
    poll_seconds=0.02,
    idle_poll_seconds=0.1,
    sweep_seconds=0.5,
    heartbeat_seconds=0.2,
    lease_seconds=10,
    max_attempts=3,
    backoff_base_seconds=0.01,
    backoff_cap_seconds=0.02,
    cooldown_failures=100,
    slot_retry_seconds=0.05,
    owner_retry_seconds=0.05,
    role_pause_seconds=0.3,
    stop_grace_seconds=1.0,
)


class _Upstream(BaseAdapter):
    """A model endpoint that echoes the prompt, counting how many requests it holds."""

    def __init__(self, model_id: str) -> None:
        super().__init__(
            ModelConfig(
                id=model_id,
                name=model_id,
                provider="openai",
                base_url=f"https://{model_id}.test",
                # The gateway's own server, so batch work may use it.
                deployment_type="self_hosted",
                pricing=_PRICING,
            )
        )
        self.running = 0
        self.peak = 0
        self.calls: Counter[str] = Counter()
        self.gate: asyncio.Event | None = None

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> dict:
        prompt = messages[-1]["content"]
        self.calls[prompt] += 1
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            if self.gate is not None:
                await self.gate.wait()
            await asyncio.sleep(0.01)
            return self.format_response(
                content=f"echo {prompt}",
                model=self.config.id,
                usage=UsageInfo(prompt_tokens=100, completion_tokens=50, total_tokens=150),
            )
        finally:
            self.running -= 1

    async def stream_chat_completion(self, messages, **params):  # pragma: no cover
        raise AssertionError("batch items never stream")
        yield


@pytest_asyncio.fixture
async def pool():
    pool = await postgres.create_pool(min_size=1, max_size=10)
    try:
        yield pool
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def owner(pool):
    """An internal user with a live API key; everything of theirs is removed afterwards."""
    tag = uuid.uuid4().hex[:10]
    user_id, key_hash = f"u-bwe2e-{tag}", f"hash-bwe2e-{tag}"
    op_store = PostgresOperationalStore(pool)
    await op_store.create_user(
        user_id=user_id, email=f"{tag}@bwe2e.test", password_hash="x", email_verified=True
    )
    await op_store.update_user_fields(user_id, role="internal")
    await op_store.create_key(
        key_hash=key_hash,
        key_prefix=f"sk-bwe2e-{tag}",
        user_id=user_id,
        account_id=user_id,
        quota_daily_cost_usd=Decimal("100.00"),
    )
    try:
        yield {"user_id": user_id, "key_hash": key_hash, "op_store": op_store}
    finally:
        await BatchStore(pool).delete_user_batches(user_id)
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM user_daily_cost WHERE user_id = $1", user_id)
            await conn.execute("DELETE FROM api_keys WHERE user_id = $1", user_id)
            await conn.execute("DELETE FROM users WHERE id = $1", user_id)


@pytest_asyncio.fixture
async def gateway(pool, owner):
    """The services a gateway process holds, around two stubbed models."""
    models = {name: _Upstream(f"{name}-{uuid.uuid4().hex[:6]}") for name in ("a", "b")}
    router = FixedRouter()
    for upstream in models.values():
        router.register_route(upstream.config.id, [(upstream, 1.0)])
    store = BatchStore(pool)
    services = AppServices(
        router=router,
        operational_store=owner["op_store"],
        user_concurrency_limiter=UserConcurrencyLimiter(
            static_limits_provider({"free": 3, "pro": 3, "internal": 50, "admin": 0})
        ),
        batch_store=store,
        batch_model_limits=BatchModelLimits(store, ttl=0.05),
    )
    app = FastAPI()
    app.state.services = services
    workers: list[BatchScheduler] = []

    def start_worker(name: str) -> BatchScheduler:
        worker = BatchScheduler(
            app=app,
            services=services,
            store=store,
            limits=services.batch_model_limits,
            worker_id=f"{name}-{uuid.uuid4().hex[:6]}",
            timings=_TIMINGS,
        )
        worker.start()
        workers.append(worker)
        return worker

    try:
        yield MagicMock(store=store, models=models, services=services, start_worker=start_worker)
    finally:
        for worker in workers:
            await worker.stop()
        for upstream in models.values():
            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM batch_model_limits WHERE model_id = $1", upstream.config.id
                )


async def _create(store: BatchStore, owner: dict, items: list[tuple[str, str]]) -> str:
    """Store a batch of ``(custom_id, model_id)`` requests for *owner*; return its id."""
    batch_id = f"batch_{uuid.uuid4().hex}"
    await store.create_batch(
        batch_id=batch_id,
        user_id=owner["user_id"],
        key_hash=owner["key_hash"],
        endpoint="/v1/chat/completions",
        model_ids=sorted({model for _, model in items}),
        items=[
            {
                "custom_id": custom_id,
                "model_id": model,
                "request": {"model": model, "messages": [{"role": "user", "content": custom_id}]},
            }
            for custom_id, model in items
        ],
        metadata=None,
        completion_window_seconds=3600,
    )
    return batch_id


async def _until(predicate, *, timeout: float = 20.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


async def _status(store: BatchStore, batch_id: str) -> str | None:
    row = await store.get_batch(batch_id)
    return row["status"] if row else None


async def _status_is(store: BatchStore, batch_id: str, status: str) -> bool:
    return await _status(store, batch_id) == status


async def _failed_count_is(store: BatchStore, batch_id: str, count: int) -> bool:
    row = await store.get_batch(batch_id)
    return row is not None and row["status"] == "failed" and row["failed_count"] == count


async def _paused(store: BatchStore, batch_id: str) -> bool:
    row = await store.get_batch(batch_id)
    return row is not None and row["paused_until"] is not None


async def test_two_workers_drain_a_batch_within_the_deployment_wide_cap(
    gateway, owner, monkeypatch
):
    """Every request runs exactly once, no model ever exceeds its cap, and spend is counted."""
    # Below model b's six requests, so the default cap is what holds it back.
    monkeypatch.setenv("BATCH_MODEL_CONCURRENCY", "4")
    store, a, b = gateway.store, gateway.models["a"], gateway.models["b"]
    await store.set_model_limit(a.config.id, 2, "test")
    items = [(f"a{i}", a.config.id) for i in range(12)] + [(f"b{i}", b.config.id) for i in range(6)]
    batch_id = await _create(store, owner, items)

    gateway.start_worker("one")
    gateway.start_worker("two")
    await _until(
        lambda: _status_is(store, batch_id, "completed"), what="the batch to complete", timeout=30
    )

    assert a.peak <= 2, "two workers together must hold model a at its cap"
    assert b.peak <= 4, "model b runs at the default cap"
    assert set(a.calls.values()) == {1} and len(a.calls) == 12
    assert set(b.calls.values()) == {1} and len(b.calls) == 6

    row = await store.get_batch(batch_id)
    assert (row["completed_count"], row["failed_count"]) == (18, 0)
    assert row["cost_usd"] == pytest.approx(18 * _ITEM_COST)
    results = await batch_results.read_all(store, batch_id)
    assert {r["custom_id"]: r["response"]["choices"][0]["message"]["content"] for r in results} == {
        custom_id: f"echo {custom_id}" for custom_id, _ in items
    }
    assert all(r["request_id"] for r in results)
    # The owner was charged as for their own requests. The counters are written
    # in the background (spend_ledger), so the last charge can land after the
    # batch reads completed.
    await _until(
        lambda: _charged_at_least(store._pool, owner["user_id"], 18 * _ITEM_COST),
        what="every charge to land",
    )
    async with store._pool.acquire() as conn:
        spent = await conn.fetchval(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM user_daily_cost WHERE user_id = $1",
            owner["user_id"],
        )
    assert float(spent) == pytest.approx(18 * _ITEM_COST)


async def test_an_admin_raises_a_models_cap_while_its_batch_runs(gateway, owner):
    """The per-model cap applies to the very next claim, without restarting anything."""
    store, a = gateway.store, gateway.models["a"]
    await store.set_model_limit(a.config.id, 1, "test")
    a.gate = asyncio.Event()
    batch_id = await _create(store, owner, [(f"a{i}", a.config.id) for i in range(6)])
    gateway.start_worker("one")

    await _until(lambda: a.running == 1, what="one request running")
    await asyncio.sleep(0.2)
    assert a.running == 1, "the cap of 1 holds while the batch waits"

    await store.set_model_limit(a.config.id, 3, "test")
    gateway.services.batch_model_limits.invalidate()
    await _until(lambda: a.running == 3, what="the raised cap to fill")
    assert a.peak == 3

    a.gate.set()
    await _until(lambda: _status_is(store, batch_id, "completed"), what="the batch to complete")


async def test_a_revoked_key_fails_the_batch_without_calling_upstream(gateway, owner):
    store, a = gateway.store, gateway.models["a"]
    batch_id = await _create(store, owner, [(f"a{i}", a.config.id) for i in range(3)])
    await owner["op_store"].revoke_key(owner["user_id"])

    gateway.start_worker("one")
    # The worker claims all three at once. The first to find the key revoked
    # fails the batch while the others may still be claimed; each of those
    # takes the batch's verdict when it hands its claim back, so the count
    # settles a moment after the status flips.
    await _until(lambda: _failed_count_is(store, batch_id, 3), what="the batch to fail")

    row = await store.get_batch(batch_id)
    assert row["status"] == "failed"
    assert row["error"]["code"] == "owner_unauthorized"
    results = await batch_results.read_all(store, batch_id)
    assert {r["error"]["code"] for r in results} == {"batch_failed"}
    assert not a.calls


async def test_an_owner_whose_role_drops_is_paused_until_it_returns(gateway, owner):
    store, a = gateway.store, gateway.models["a"]
    await owner["op_store"].update_user_fields(owner["user_id"], role="pro")
    batch_id = await _create(store, owner, [(f"a{i}", a.config.id) for i in range(3)])

    gateway.start_worker("one")
    await _until(lambda: _paused(store, batch_id), what="the owner's batch to be paused")
    assert not a.calls
    assert await _status(store, batch_id) in ("validating", "in_progress")

    await owner["op_store"].update_user_fields(owner["user_id"], role="internal")
    await _until(lambda: _status_is(store, batch_id, "completed"), what="the batch to complete")
    assert len(a.calls) == 3


async def test_a_spent_daily_quota_pauses_the_owner_and_checks_again_within_the_hour(
    gateway, owner
):
    store, a = gateway.store, gateway.models["a"]
    await owner["op_store"].update_key(owner["user_id"], quota_daily_cost_usd=Decimal("0.001"))
    async with store._pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_daily_cost (user_id, day, cost_usd) "
            "VALUES ($1, to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD'), 1)",
            owner["user_id"],
        )
    batch_id = await _create(store, owner, [(f"a{i}", a.config.id) for i in range(2)])

    gateway.start_worker("one")
    await _until(lambda: _paused(store, batch_id), what="the batch to be paused")

    row = await store.get_batch(batch_id)
    # Paused until the quota renews at the next UTC midnight, or the hourly
    # check before it: a quota raised meanwhile takes effect then, not at
    # midnight.
    created = row["created_at"].astimezone(UTC)
    midnight = (created + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    recheck = created + timedelta(seconds=_TIMINGS.budget_recheck_seconds)
    assert row["paused_until"] <= min(midnight, recheck) + timedelta(seconds=30)
    assert row["paused_until"] > datetime.now(UTC)
    assert row["paused_reason"] == "quota"
    assert row["status"] in ("validating", "in_progress")
    assert not a.calls


async def test_cancelling_lets_running_requests_finish_and_drops_the_rest(gateway, owner):
    store, a = gateway.store, gateway.models["a"]
    await store.set_model_limit(a.config.id, 2, "test")
    a.gate = asyncio.Event()
    batch_id = await _create(store, owner, [(f"a{i}", a.config.id) for i in range(6)])
    gateway.start_worker("one")
    await _until(lambda: a.running == 2, what="two requests running")

    row = await store.cancel_batch(batch_id, user_id=owner["user_id"])
    assert row["status"] == "cancelling"

    a.gate.set()
    await _until(lambda: _status_is(store, batch_id, "cancelled"), what="the batch to cancel")
    row = await store.get_batch(batch_id)
    assert row["completed_count"] == 2
    statuses = Counter(r["status"] for r in await batch_results.read_all(store, batch_id))
    assert statuses == {"completed": 2, "cancelled": 4}
    assert len(a.calls) == 2


async def test_a_dead_workers_requests_are_taken_over_once_their_leases_lapse(gateway, owner):
    store, b = gateway.store, gateway.models["b"]
    batch_id = await _create(store, owner, [(f"b{i}", b.config.id) for i in range(2)])
    claimed = await store.claim_items(
        model_id=b.config.id, worker_id="dead", limit=2, max_running=4, lease_seconds=1
    )
    assert len(claimed) == 2

    gateway.start_worker("one")
    await _until(lambda: _status_is(store, batch_id, "completed"), what="the batch to complete")
    assert set(b.calls.values()) == {1}


async def test_a_lost_lease_reruns_the_item_and_settles_it_once_with_the_lost_cost_unknown(
    gateway, owner, pool, monkeypatch
):
    """What a lost lease costs, as it is today (issue #1690, design Q8).

    A worker whose lease lapses mid-call (here: its loop is stuck -- it neither
    heartbeats nor claims again) is not told; its call runs on. Another worker
    re-claims the item and runs it again. The store's fence keeps the outcome single: the item settles once,
    on the re-claiming attempt, and the stale worker's late answer changes
    nothing. The lost attempt is closed as ``abandoned`` with an unknown cost,
    counted in the batch's ``unknown_cost_count`` rather than as zero. What is
    *not* single is the upstream: it ran twice, and the owner was charged
    twice. This test records that so a change to it is deliberate; it is not a
    guarantee, and nothing here promises exactly-once execution or billing
    across attempts.
    """
    import dataclasses

    from fastapi import FastAPI

    store, upstream = gateway.store, gateway.models["a"]
    entered_first, release_first = asyncio.Event(), asyncio.Event()
    entered: list[int] = []
    answered: list[int] = []
    real_completion = upstream.chat_completion

    async def numbered_completion(messages, **params):
        entered.append(len(entered) + 1)
        n = entered[-1]
        if n == 1:
            entered_first.set()
            await release_first.wait()
        response = await real_completion(messages, **params)
        response["choices"][0]["message"]["content"] += f" #{n}"
        answered.append(n)
        return response

    monkeypatch.setattr(upstream, "chat_completion", numbered_completion)
    batch_id = await _create(store, owner, [("lost", upstream.config.id)])
    app = FastAPI()
    app.state.services = gateway.services
    stalled = BatchScheduler(
        app=app,
        services=gateway.services,
        store=store,
        limits=gateway.services.batch_model_limits,
        worker_id=f"stalled-{uuid.uuid4().hex[:6]}",
        # A one-second lease it never renews: lost while its call is held.
        timings=dataclasses.replace(_TIMINGS, lease_seconds=1, heartbeat_seconds=3600),
    )
    stalled.start()
    try:
        await asyncio.wait_for(entered_first.wait(), timeout=10)

        async def stuck(*args, **kwargs):
            return None

        # From here the stalled worker's loop does nothing: no claim, no renewal.
        monkeypatch.setattr(stalled, "_top_up", stuck)
        gateway.start_worker("healthy")
        await _until(lambda: _status_is(store, batch_id, "completed"), what="the re-claim")

        settled = await store.get_batch(batch_id)
        (result,) = await batch_results.read_all(store, batch_id)
        assert result["response"]["choices"][0]["message"]["content"].endswith("#2")
        assert (settled["completed_count"], settled["failed_count"]) == (1, 0)

        release_first.set()
        await _until(lambda: answered == [2, 1], what="the stale call to return")
        await _until(lambda: not stalled._in_flight, what="the stale worker to give up the item")
    finally:
        release_first.set()
        await stalled.stop()

    # The stale answer changed nothing: one settlement, the re-claim's.
    after = await store.get_batch(batch_id)
    (result,) = await batch_results.read_all(store, batch_id)
    assert result["response"]["choices"][0]["message"]["content"].endswith("#2")
    assert (after["completed_count"], after["failed_count"]) == (1, 0)
    assert float(after["cost_usd"]) == pytest.approx(_ITEM_COST)
    assert after["unknown_cost_count"] == 1
    async with pool.acquire() as conn:
        attempts = await conn.fetch(
            "SELECT attempt_no, worker_id, outcome, cost_status FROM batch_attempts "
            "WHERE batch_id = $1 ORDER BY attempt_no",
            batch_id,
        )
        charged = await conn.fetchval(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM user_daily_cost WHERE user_id = $1",
            owner["user_id"],
        )
    assert [(a["attempt_no"], a["outcome"], a["cost_status"]) for a in attempts] == [
        (1, "abandoned", "unknown"),
        (2, "succeeded", "billed"),
    ]
    assert attempts[0]["worker_id"].startswith("stalled-")
    assert attempts[1]["worker_id"].startswith("healthy-")
    # Not exactly-once: both calls reached the upstream and both were charged.
    assert sum(upstream.calls.values()) == 2
    await _until(
        lambda: _charged_at_least(pool, owner["user_id"], 2 * _ITEM_COST),
        what="both charges to land",
    )
    assert float(charged) <= 2 * _ITEM_COST + 1e-12


async def _charged_at_least(pool, user_id: str, amount: float) -> bool:
    async with pool.acquire() as conn:
        total = await conn.fetchval(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM user_daily_cost WHERE user_id = $1", user_id
        )
    return float(total) >= amount - 1e-12


async def test_a_worker_never_reclaims_an_item_it_is_still_running(
    gateway, owner, pool, monkeypatch
):
    """A worker whose lease lapsed under an item it is running never claims it again.

    Its heartbeat could not keep the lease (here: none runs at all), so the item
    is claimable by the store's own rules; but every claim this worker makes
    leaves out the items it is running, so the upstream is called once. The
    item settles on its one attempt, billed once, and the worker's own
    bookkeeping drains.
    """
    import dataclasses

    from fastapi import FastAPI

    store, upstream = gateway.store, gateway.models["a"]
    entered_first, release_first = asyncio.Event(), asyncio.Event()
    entered: list[int] = []
    answered: list[int] = []
    real_completion = upstream.chat_completion

    async def numbered_completion(messages, **params):
        entered.append(len(entered) + 1)
        n = entered[-1]
        if n == 1:
            entered_first.set()
            await release_first.wait()
        response = await real_completion(messages, **params)
        response["choices"][0]["message"]["content"] += f" #{n}"
        answered.append(n)
        return response

    monkeypatch.setattr(upstream, "chat_completion", numbered_completion)
    batch_id = await _create(store, owner, [("self", upstream.config.id)])
    app = FastAPI()
    app.state.services = gateway.services
    worker = BatchScheduler(
        app=app,
        services=gateway.services,
        store=store,
        limits=gateway.services.batch_model_limits,
        worker_id=f"lapsing-{uuid.uuid4().hex[:6]}",
        timings=dataclasses.replace(_TIMINGS, lease_seconds=1, heartbeat_seconds=3600),
    )
    tracked = []
    track = worker._track

    def tracking(item):
        entry = track(item)
        tracked.append(entry)
        return entry

    monkeypatch.setattr(worker, "_track", tracking)
    worker.start()
    try:
        await asyncio.wait_for(entered_first.wait(), timeout=10)
        # Well past the lease, with a round every few milliseconds.
        await asyncio.sleep(2.5)
        assert entered == [1]
        assert len(tracked) == 1
        release_first.set()
        await _until(lambda: _status_is(store, batch_id, "completed"), what="the item to settle")
        await asyncio.wait_for(asyncio.gather(*(e.task for e in tracked)), timeout=20)
        # A done callback forgets the item, one loop pass after its task ends;
        # gather over a finished task returns without that pass.
        await _until(lambda: not worker._in_flight, what="the worker to forget the item")
        assert dict(worker._running) == {}
    finally:
        release_first.set()
        await worker.stop()

    settled = await store.get_batch(batch_id)
    (result,) = await batch_results.read_all(store, batch_id)
    assert result["response"]["choices"][0]["message"]["content"].endswith("#1")
    assert (settled["completed_count"], settled["failed_count"]) == (1, 0)
    assert float(settled["cost_usd"]) == pytest.approx(_ITEM_COST)
    assert settled["unknown_cost_count"] == 0
    async with pool.acquire() as conn:
        attempts = await conn.fetch(
            "SELECT attempt_no, worker_id, outcome, cost_status FROM batch_attempts "
            "WHERE batch_id = $1 ORDER BY attempt_no",
            batch_id,
        )
    assert [(a["attempt_no"], a["outcome"], a["cost_status"]) for a in attempts] == [
        (1, "succeeded", "billed"),
    ]
    assert {a["worker_id"] for a in attempts} == {worker.worker_id}
    assert entered == answered == [1]
    await _until(
        lambda: _charged_at_least(pool, owner["user_id"], _ITEM_COST),
        what="the charge to land",
    )


async def test_an_uncommitted_response_does_not_spend_the_budget_the_scheduler_reads(
    gateway, owner, pool, monkeypatch
):
    """The scheduler's own result-budget check sees only committed responses.

    Both requests are claimed by one worker. The first one's response fills
    the batch's result budget exactly, and its completion stops at its last
    step, before it commits. Meanwhile the worker runs the second request the
    way it runs every claimed item (``_run_item``, which judges the budget
    with ``_results_full`` before calling upstream). Then the first completion
    rolls back: nothing was stored, so the second must have run and kept its
    response, not been failed as ``result_too_large`` without running.
    """
    import dataclasses

    from fastapi import FastAPI

    from serving.batch import scheduler as scheduler_module
    from serving.storage import batch_store as batch_store_module

    store, upstream = gateway.store, gateway.models["a"]
    budget = 4096
    real_config = scheduler_module.batch_config
    monkeypatch.setattr(
        scheduler_module,
        "batch_config",
        lambda: dataclasses.replace(real_config(), max_results_per_batch_bytes=budget),
    )
    app = FastAPI()
    app.state.services = gateway.services
    worker = BatchScheduler(
        app=app,
        services=gateway.services,
        store=store,
        limits=gateway.services.batch_model_limits,
        worker_id=f"budget-{uuid.uuid4().hex[:6]}",
        timings=_TIMINGS,
    )
    batch_id = await _create(
        store, owner, [("one", upstream.config.id), ("two", upstream.config.id)]
    )
    claimed = await store.claim_items(
        model_id=upstream.config.id,
        worker_id=worker._worker_id,
        limit=2,
        max_running=10,
        lease_seconds=_TIMINGS.lease_seconds,
    )
    first, second = sorted(claimed, key=lambda item: item["id"])

    # A response of exactly the budget's size.
    filler = {"text": ""}
    filler["text"] = "x" * (budget - len(batch_store_module._dump_json(filler)))
    assert len(batch_store_module._dump_json(filler)) == budget

    held, release = asyncio.Event(), asyncio.Event()
    real_settle = store._settle

    async def settle(conn, settled_batch, status):
        if not held.is_set():
            held.set()
            await release.wait()
            raise RuntimeError("the first completion rolls back after writing its response")
        return await real_settle(conn, settled_batch, status)

    monkeypatch.setattr(store, "_settle", settle)
    judged_full: list[str] = []
    real_complete = worker._complete

    async def complete(entry, **kwargs):
        if (kwargs.get("error") or {}).get("code") == "result_too_large":
            judged_full.append(str(entry.item_id))
        return await real_complete(entry, **kwargs)

    monkeypatch.setattr(worker, "_complete", complete)

    filling = asyncio.create_task(
        store.complete_item(
            item_id=first["id"],
            worker_id=worker._worker_id,
            attempt=first["attempt_seq"],
            response=filler,
            error=None,
            status_code=200,
            max_batch_result_bytes=budget,
        )
    )
    running = None
    try:
        await asyncio.wait_for(held.wait(), timeout=10)
        entry = worker._track(second)
        running = asyncio.create_task(worker._run_item(entry, second))
        # The worker has judged the second request: it called upstream, or it
        # failed it on the budget the first completion has not committed.
        await _until(
            lambda: upstream.calls["two"] > 0 or judged_full,
            what="the worker to judge the second request",
        )
    finally:
        release.set()
    with pytest.raises(RuntimeError):
        await filling
    if running is not None:
        await asyncio.wait_for(running, timeout=20)

    assert judged_full == []
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status, error, response FROM batch_items WHERE id = $1", second["id"]
        )
        first_status = await conn.fetchval(
            "SELECT status FROM batch_items WHERE id = $1", first["id"]
        )
    assert row["status"] == "completed", dict(row)
    assert row["response"] is not None
    assert upstream.calls["two"] == 1
    # The rolled-back completion stored nothing: the first is still running.
    assert first_status == "running"
    assert batch_id == first["batch_id"] == second["batch_id"]
