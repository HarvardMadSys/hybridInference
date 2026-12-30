"""Experiment results against PostgreSQL: writes, the erasure fence, reads and purges."""

from __future__ import annotations

import asyncio
import hashlib
import math
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio

from serving.experiments.observe import row_outcome, shadow_outcome
from serving.storage import experiment_store
from serving.storage.erasure_fence import establish_erasure_fence, fence_account_digest
from serving.storage.experiment_store import (
    MAX_MINUTE_SAMPLES,
    MAX_PAGE_SIZE,
    ArmOutcome,
    ExperimentResult,
    ExperimentStore,
    MinuteSampleLimitReached,
    ShadowOutcome,
    purge_expired,
    result_experiment_ids,
    retention_job,
)
from serving.storage.postgres_log import PostgresLogStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

SECRET = postgres.FENCE_SECRET
HOUR = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def world():
    pool = await postgres.create_pool(min_size=1, max_size=4)
    tag = uuid.uuid4().hex[:10]
    users = [f"u-experiment-{tag}", f"u-experiment-kept-{tag}"]
    try:
        yield pool, tag, users
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM experiment_results WHERE experiment_id LIKE $1", f"%{tag}%"
            )
            await conn.execute(
                "DELETE FROM erasure_fence WHERE account_digest = ANY($1)",
                [fence_account_digest(user, SECRET) for user in users],
            )
        await pool.close()


def _sample(
    experiment_id: str, shadow_request_id: str, *, version: int = 1, **fields
) -> ExperimentResult:
    return ExperimentResult(
        experiment_id=experiment_id,
        experiment_version=version,
        variant_kind="engine",
        shadow_request_id=shadow_request_id,
        source_model="model-a",
        surface="chat",
        target_mode="route",
        target_model="model-a",
        target_route_id="route-b",
        **fields,
    )


def _ok(latency: int, text: str = "answer", **fields) -> ArmOutcome:
    return ArmOutcome(status_code=200, latency_ms=latency, response_text=text, **fields)


def _shadow(status: str = "ok", latency: int | None = None, text: str | None = None, **fields):
    return ShadowOutcome(status=status, latency_ms=latency, response_text=text, **fields)


async def _row(pool, experiment_id: str, shadow_request_id: str):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM experiment_results WHERE experiment_id = $1 AND shadow_request_id = $2",
            experiment_id,
            shadow_request_id,
        )


async def _stamp(pool, experiment_id: str, shadow_request_id: str, at: datetime) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE experiment_results SET created_at = $3 "
            "WHERE experiment_id = $1 AND shadow_request_id = $2",
            experiment_id,
            shadow_request_id,
            at,
        )


async def test_the_two_arms_of_a_sample_may_arrive_in_either_order(world):
    pool, tag, (user, _) = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    shadow = _sample(
        experiment_id,
        "shd-1",
        user_id=user,
        shadow=_shadow(latency=150, text="hello", error_class=None),
        metadata={"shadow": "first"},
    )
    # The primary's write is the one that knows the user's request id.
    primary = _sample(
        experiment_id,
        "shd-1",
        user_id=user,
        primary_request_id="req-1",
        primary=_ok(100, "hello", endpoint_id="model-a:local"),
        metadata={"primary": "second"},
    )

    assert await store.record(shadow)
    assert await store.record(primary)
    # A repeated write changes nothing.
    assert await store.record(primary)

    row = await _row(pool, experiment_id, "shd-1")
    assert (row["primary_latency_ms"], row["shadow_latency_ms"]) == (100, 150)
    assert row["primary_endpoint_id"] == "model-a:local"
    assert (row["shadow_status"], row["primary_request_id"]) == ("ok", "req-1")
    assert (row["experiment_version"], row["variant_kind"]) == (1, "engine")
    assert row["primary_response_hash"] == row["shadow_response_hash"]
    assert (row["primary_response_chars"], row["shadow_response_chars"]) == (5, 5)
    assert '"shadow": "first"' in row["metadata"] and '"primary": "second"' in row["metadata"]
    async with pool.acquire() as conn:
        rows = await conn.fetchval(
            "SELECT count(*) FROM experiment_results WHERE experiment_id = $1", experiment_id
        )
    assert rows == 1


async def test_a_row_is_dated_by_its_sample_and_keeps_its_first_date(world):
    pool, tag, (user, _) = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    sampled = HOUR - timedelta(minutes=5)

    assert await store.record(
        _sample(experiment_id, "shd-1", user_id=user, shadow=_shadow(), created_at=sampled)
    )
    # A later write with another time, or none, leaves the first.
    assert await store.record(
        _sample(experiment_id, "shd-1", user_id=user, primary=_ok(10), created_at=HOUR)
    )
    assert await store.record(_sample(experiment_id, "shd-1", user_id=user, primary=_ok(10)))
    assert (await _row(pool, experiment_id, "shd-1"))["created_at"] == sampled

    # Without a time of its own, a row is dated by its first write.
    before = datetime.now(UTC)
    assert await store.record(_sample(experiment_id, "shd-2", primary=_ok(10)))
    dated = (await _row(pool, experiment_id, "shd-2"))["created_at"]
    assert before - timedelta(seconds=5) <= dated <= datetime.now(UTC) + timedelta(seconds=5)


async def test_an_answer_digested_ahead_matches_its_text(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    chars, digest = store.digest("hello")
    assert await store.record(
        _sample(
            experiment_id,
            "shd-1",
            primary=_ok(10, "hello"),
            shadow=ShadowOutcome(status="ok", response_chars=chars, response_hash=digest),
        )
    )
    row = await _row(pool, experiment_id, "shd-1")
    assert row["shadow_response_hash"] == row["primary_response_hash"]
    assert row["shadow_response_chars"] == row["primary_response_chars"] == 5
    assert row["shadow_response"] is None


async def test_text_is_kept_only_when_the_experiment_and_the_deployment_both_allow_it(world):
    pool, tag, _ = world
    experiment_id = f"t-{tag}"
    arms = {"primary": _ok(10, "primary says"), "shadow": _shadow(latency=12, text="copy says")}
    for persist, wanted, shadow_id in (
        (True, True, "shd-both"),
        (True, False, "shd-test-off"),
        (False, True, "shd-deployment-off"),
    ):
        store = ExperimentStore(pool, persist_text=persist, fence_secret=SECRET)
        await store.record(
            _sample(experiment_id, shadow_id, store_text=wanted, prompt_text="the prompt", **arms)
        )

    kept = await _row(pool, experiment_id, "shd-both")
    assert (kept["prompt"], kept["primary_response"], kept["shadow_response"]) == (
        "the prompt",
        "primary says",
        "copy says",
    )
    for shadow_id in ("shd-test-off", "shd-deployment-off"):
        row = await _row(pool, experiment_id, shadow_id)
        assert (row["prompt"], row["primary_response"], row["shadow_response"]) == (
            None,
            None,
            None,
        )
        # The lengths and hashes are kept either way.
        assert (row["primary_response_chars"], row["shadow_response_chars"]) == (12, 9)
        assert row["primary_response_hash"] != row["shadow_response_hash"]

    store = ExperimentStore(pool, persist_text=True, fence_secret=SECRET)
    shown = await store.get_sample(experiment_id, "shd-both", since=HOUR - timedelta(days=30))
    assert shown["shadow_response"] == "copy says" and shown["metadata"] == {}
    assert await store.get_sample(experiment_id, "shd-none", since=HOUR) is None


async def test_an_erased_account_gets_no_row(world):
    pool, tag, (erased, kept) = world
    async with pool.acquire() as conn, conn.transaction():
        await establish_erasure_fence(conn, fence_key=fence_account_digest(erased, SECRET))
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"

    assert not await store.record(
        _sample(experiment_id, "shd-user", user_id=erased, primary=_ok(1))
    )
    assert not await store.record(
        _sample(experiment_id, "shd-owner", credential_owner_id=erased, primary=_ok(1))
    )
    assert await store.record(_sample(experiment_id, "shd-kept", user_id=kept, primary=_ok(1)))

    assert await _row(pool, experiment_id, "shd-user") is None
    assert await _row(pool, experiment_id, "shd-owner") is None
    assert await _row(pool, experiment_id, "shd-kept") is not None


async def test_a_write_racing_the_hard_delete_waits_for_it_then_sees_the_tombstone(world):
    pool, tag, (erased, _) = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    hard_delete = await postgres.connect()
    deleting = hard_delete.transaction()
    await deleting.start()
    committed = False
    try:
        await establish_erasure_fence(hard_delete, fence_key=fence_account_digest(erased, SECRET))
        write = asyncio.ensure_future(
            store.record(_sample(f"t-{tag}", "shd-1", user_id=erased, shadow=_shadow()))
        )
        await asyncio.sleep(0.3)
        assert not write.done()
        await deleting.commit()
        committed = True
        written = await asyncio.wait_for(write, 10)
    finally:
        if not committed:
            await deleting.rollback()
        await hard_delete.close()

    assert written is False
    assert await _row(pool, f"t-{tag}", "shd-1") is None


async def test_the_hard_delete_removes_the_rows_naming_the_account(world):
    pool, tag, (erased, kept) = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    await store.record(_sample(experiment_id, "shd-caller", user_id=erased, primary=_ok(1)))
    await store.record(
        _sample(experiment_id, "shd-owner", credential_owner_id=erased, primary=_ok(1))
    )
    await store.record(_sample(experiment_id, "shd-kept", user_id=kept, primary=_ok(1)))

    counts = await PostgresLogStore(pool, fence_secret=SECRET).hard_delete_user_data(erased)

    assert counts["experiment_results"] == 2
    assert await _row(pool, experiment_id, "shd-kept") is not None
    # A copy that finishes afterwards finds the tombstone.
    assert not await store.record(
        _sample(experiment_id, "shd-late", user_id=erased, shadow=_shadow())
    )
    assert await _row(pool, experiment_id, "shd-late") is None


async def _seed_summary(pool, store: ExperimentStore, experiment_id: str) -> None:
    samples = {
        "both-ok-stream": {
            "stream": True,
            "primary": _ok(
                100,
                "hello",
                ttft_ms=10,
                completion_tokens=10,
                cost_usd=Decimal("0.001"),
                endpoint_id="a:1",
                finish_reason="stop",
            ),
            "shadow": _shadow(
                latency=150,
                text="hello",
                ttft_ms=20,
                completion_tokens=12,
                cost_usd=Decimal("0.002"),
                endpoint_id="b:1",
                finish_reason="stop",
            ),
        },
        "both-ok": {
            "primary": _ok(200, "a", cost_usd=0.003, endpoint_id="a:1", finish_reason="stop"),
            "shadow": _shadow(
                latency=260, text="b", cost_usd=0.004, endpoint_id="b:1", finish_reason="length"
            ),
        },
        "shadow-failed": {
            "primary": _ok(50, endpoint_id="a:2"),
            "shadow": _shadow("error", latency=5, error_class="http_500", status_code=500),
        },
        "primary-failed": {
            "primary": ArmOutcome(status_code=502, error="bad gateway", endpoint_id="a:2"),
            "shadow": _shadow(latency=80, text="fine"),
        },
        "declined": {"primary": _ok(70), "decline_reason": "cap_full"},
        "shadow-cancelled": {"primary": _ok(70), "shadow": _shadow("cancelled")},
        "client-left": {
            "primary": ArmOutcome(status_code=499, error="client disconnected"),
            "shadow": _shadow(latency=90, text="x"),
        },
        "primary-missing": {"shadow": _shadow(latency=90, text="y")},
    }
    for shadow_request_id, fields in samples.items():
        assert await store.record(_sample(experiment_id, shadow_request_id, **fields))
        await _stamp(pool, experiment_id, shadow_request_id, HOUR + timedelta(minutes=30))


async def test_the_summary_compares_the_arms(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    await _seed_summary(pool, store, experiment_id)

    summary = await store.summary(
        experiment_id, since=HOUR, until=HOUR + timedelta(hours=1), bucket_seconds=3600
    )

    assert summary["counts"] == {
        "sampled": 8,
        "declined": 1,
        "copied": 7,
        "primary_missing": 1,
        "shadow_missing": 0,
    }
    assert summary["outcomes"] == {
        "both_ok": 2,
        "primary_ok_shadow_failed": 1,
        "primary_failed_shadow_ok": 1,
        "both_failed": 0,
        "aborted": 2,
    }
    success = summary["success"]
    assert (success["n"], success["primary_rate"], success["shadow_rate"]) == (4, 0.75, 0.75)
    assert success["delta"] == 0
    # d = (0, 0, -1, +1): sd = sqrt(2/3); t(3) = 3.182.
    half = 3.182 * math.sqrt(2 / 3) / 2
    assert success["ci95_low"] == pytest.approx(-half)
    assert success["ci95_high"] == pytest.approx(half)

    latency = summary["metrics"]["latency_ms"]
    assert latency["primary"]["n"] == 2 and latency["primary"]["p50"] == 150
    assert latency["shadow"]["mean"] == 205
    delta = latency["delta"]
    assert (delta["n"], delta["mean"], delta["median"]) == (2, 55, 55)
    half = 12.706 * math.sqrt(50) / math.sqrt(2)
    assert delta["ci95_low"] == pytest.approx(55 - half)
    ttft = summary["metrics"]["ttft_ms"]["delta"]
    assert (ttft["n"], ttft["mean"], ttft["ci95_low"]) == (1, 10, None)
    cost = summary["metrics"]["cost_usd"]["delta"]
    assert cost["mean"] == pytest.approx(0.001)

    assert summary["answers"] == {"compared": 2, "identical": 1, "finish_reasons_differ": 1}
    assert summary["cost"]["shadow_usd"] == pytest.approx(0.006)
    assert summary["cost"]["primary_usd"] == pytest.approx(0.004)
    assert summary["declines"] == [{"reason": "cap_full", "count": 1}]
    assert {(s["status"], s["error_class"]): s["count"] for s in summary["shadow_statuses"]} == {
        ("ok", None): 5,
        ("error", "http_500"): 1,
        ("cancelled", None): 1,
    }
    streams = {row["key"]: row["samples"] for row in summary["breakdowns"]["stream"]}
    assert streams == {"stream": 1, "non_stream": 7}
    endpoints = {row["key"]: row for row in summary["breakdowns"]["shadow_endpoint"]}
    assert endpoints["b:1"]["both_ok"] == 2
    assert endpoints["b:1"]["latency_delta_ms"] == 55
    (bucket,) = summary["buckets"]
    assert bucket["start"] == HOUR
    assert (bucket["samples"], bucket["both_ok"], bucket["shadow_failed"]) == (8, 2, 1)
    assert bucket["primary_latency_p50"] == 150


async def test_throughput_compares_only_streams_measurable_in_both_arms(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"

    Arm = tuple[int, int | None, int | None]

    def arms(user: Arm, shadow: Arm, *, stream: bool = True):
        """A sample of two OK arms, each given as (latency, time to first token, tokens)."""
        return {
            "stream": stream,
            "primary": _ok(user[0], ttft_ms=user[1], completion_tokens=user[2]),
            "shadow": _shadow(latency=shadow[0], ttft_ms=shadow[1], completion_tokens=shadow[2]),
        }

    samples = {
        # 200 tokens over 2 s, and 200 over 4 s, after the first token of each.
        "counted": arms((2100, 100, 201), (4100, 100, 201)),
        # The first tokens are not the output's speed: 100 tok/s in both arms.
        "slow-start": arms((2100, 100, 201), (7000, 5000, 201)),
        # The shadow decoded for under 2 s, so neither arm counts.
        "short-shadow": arms((2100, 100, 201), (2099, 100, 201)),
        "short-user": arms((2099, 100, 201), (2100, 100, 201)),
        "few-user-tokens": arms((2100, 100, 7), (2100, 100, 201)),
        "few-shadow-tokens": arms((2100, 100, 201), (2100, 100, 7)),
        "no-first-token-time": arms((2100, 100, 201), (2100, None, 201)),
        "zero-first-token-time": arms((2100, 0, 201), (2100, 100, 201)),
        "no-token-count": arms((2100, 100, None), (2100, 100, 201)),
        "not-a-stream": arms((2100, 100, 201), (4100, 100, 201), stream=False),
        "shadow-failed": {
            **arms((2100, 100, 201), (4100, 100, 201)),
            "shadow": _shadow("error", latency=4100, ttft_ms=100, completion_tokens=201),
        },
    }
    for shadow_request_id, fields in samples.items():
        assert await store.record(_sample(experiment_id, shadow_request_id, **fields))
        await _stamp(pool, experiment_id, shadow_request_id, HOUR + timedelta(minutes=30))

    summary = await store.summary(
        experiment_id, since=HOUR, until=HOUR + timedelta(hours=1), bucket_seconds=3600
    )

    speed = summary["metrics"]["decode_tps"]
    assert (speed["primary"]["n"], speed["primary"]["p50"]) == (2, 100)
    assert (speed["shadow"]["n"], speed["shadow"]["p50"]) == (2, 75)
    assert (speed["delta"]["n"], speed["delta"]["mean"]) == (2, -25)
    streams = {row["key"]: row["decode_tps_delta"] for row in summary["breakdowns"]["stream"]}
    assert streams == {"stream": -25, "non_stream": None}
    (bucket,) = summary["buckets"]
    assert (bucket["primary_decode_tps_p50"], bucket["shadow_decode_tps_p50"]) == (100, 75)


async def test_throughput_excludes_fallback_wait_from_both_arms(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"

    def log_row(attempt_ms: int, entry_ms: int, decode_ms: int) -> dict:
        return {
            "status_code": 200,
            "latency_ms": entry_ms + decode_ms,
            "ttft_ms": attempt_ms,
            "metadata": {"ttft_from_entry_ms": entry_ms},
            "usage": {"completion_tokens": 201},
        }

    for key, primary_ms, shadow_ms in (
        ("counted", 2000, 4000),
        ("short-primary", 1999, 4000),
        ("short-shadow", 2000, 1999),
    ):
        primary, _ = row_outcome(log_row(100, 10_100, primary_ms))
        shadow, _ = shadow_outcome(log_row(300, 1300, shadow_ms))
        # The two writes must keep both clocks, even when the shadow finishes first.
        for arm in ({"shadow": shadow}, {"primary": primary}):
            assert await store.record(
                _sample(experiment_id, key, stream=True, created_at=HOUR, **arm)
            )

    summary = await store.summary(
        experiment_id, since=HOUR, until=HOUR + timedelta(hours=1), bucket_seconds=3600
    )
    speed = summary["metrics"]["decode_tps"]
    assert (speed["delta"]["n"], speed["delta"]["mean"]) == (1, -50)
    assert summary["metrics"]["ttft_ms"]["delta"]["mean"] == 200
    assert summary["breakdowns"]["stream"][0]["decode_tps_delta"] == -50
    (bucket,) = summary["buckets"]
    assert (bucket["primary_decode_tps_p50"], bucket["shadow_decode_tps_p50"]) == (100, 50)


async def test_an_empty_window_summarizes_to_zeros(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)

    summary = await store.summary(
        f"t-{tag}", since=HOUR, until=HOUR + timedelta(hours=1), bucket_seconds=300
    )

    assert summary["counts"]["sampled"] == 0
    assert summary["success"]["primary_rate"] is None
    assert summary["metrics"]["latency_ms"]["primary"]["p50"] is None
    assert summary["buckets"] == [] and summary["declines"] == []


async def test_samples_page_newest_first_and_narrow_by_outcome(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, persist_text=True, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    for minute in range(5):
        shadow_id = f"shd-{minute}"
        failed = minute % 2 == 1
        await store.record(
            _sample(
                experiment_id,
                shadow_id,
                store_text=True,
                primary=_ok(10),
                shadow=_shadow("error" if failed else "ok", latency=12, text="z"),
            )
        )
        await _stamp(pool, experiment_id, shadow_id, HOUR + timedelta(minutes=minute))

    seen: list[str] = []
    cursor = None
    while True:
        page, cursor = await store.list_samples(experiment_id, since=HOUR, limit=2, before=cursor)
        seen += [row["shadow_request_id"] for row in page]
        assert all("primary_response" not in row for row in page)
        assert all(row["has_text"] for row in page)
        if cursor is None:
            break
    assert seen == ["shd-4", "shd-3", "shd-2", "shd-1", "shd-0"]

    failed, cursor = await store.list_samples(experiment_id, since=HOUR, outcome="shadow_failed")
    assert [row["shadow_request_id"] for row in failed] == ["shd-3", "shd-1"]
    assert cursor is None
    later, _ = await store.list_samples(experiment_id, since=HOUR + timedelta(minutes=3))
    assert [row["shadow_request_id"] for row in later] == ["shd-4", "shd-3"]
    with pytest.raises(ValueError):
        await store.list_samples(experiment_id, since=HOUR, outcome="sideways")


async def test_results_can_be_read_for_one_version_of_the_experiment(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    for version, shadow_request_id, minute in ((1, "shd-a", 1), (1, "shd-b", 2), (2, "shd-c", 3)):
        assert await store.record(
            _sample(
                experiment_id,
                shadow_request_id,
                version=version,
                primary=_ok(10 * version),
                shadow=_shadow(latency=12),
            )
        )
        await _stamp(pool, experiment_id, shadow_request_id, HOUR + timedelta(minutes=minute))
    until = HOUR + timedelta(hours=1)

    every = await store.summary(experiment_id, since=HOUR, until=until, bucket_seconds=3600)
    second = await store.summary(
        experiment_id, since=HOUR, until=until, bucket_seconds=3600, version=2
    )
    first_page, _ = await store.list_samples(experiment_id, since=HOUR, version=1)

    assert (every["version"], every["counts"]["sampled"]) == (None, 3)
    assert (second["version"], second["counts"]["sampled"]) == (2, 1)
    assert second["metrics"]["latency_ms"]["primary"]["p50"] == 20
    # The versions that have results are listed whatever the filter, newest first.
    assert (
        every["versions"]
        == second["versions"]
        == [
            {
                "version": 2,
                "samples": 1,
                "first_at": HOUR + timedelta(minutes=3),
                "last_at": HOUR + timedelta(minutes=3),
            },
            {
                "version": 1,
                "samples": 2,
                "first_at": HOUR + timedelta(minutes=1),
                "last_at": HOUR + timedelta(minutes=2),
            },
        ]
    )
    assert [row["shadow_request_id"] for row in first_page] == ["shd-b", "shd-a"]
    assert {row["experiment_version"] for row in first_page} == {1}


def _rank(row_id: int) -> bytes:
    """A rank that follows neither time nor row id, as the research API's does."""
    return hashlib.sha256(row_id.to_bytes(8, "big")).digest()[:16]


def _minute(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(second=0, microsecond=0)


async def _write_at(store, pool, experiment_id: str, stamps, *, fields) -> None:
    """One sample per offset from HOUR, written in that order: row ids follow it."""
    for index, offset in enumerate(stamps):
        shadow_id = f"shd-{index}"
        assert await store.record(_sample(experiment_id, shadow_id, **fields(index)))
        await _stamp(pool, experiment_id, shadow_id, HOUR + offset)


async def _by_minute(store, experiment_id: str, *, limit: int, **narrowing) -> list[str]:
    """Every sample, page by page, checking each page and cursor on the way."""
    seen: list[str] = []
    cursor = None
    for _ in range(64):
        page, cursor = await store.list_samples_by_minute(
            experiment_id, rank=_rank, limit=limit, before=cursor, **narrowing
        )
        seen += [row["shadow_request_id"] for row in page]
        assert len(seen) == len(set(seen)), "a sample came twice"
        assert all("primary_response" not in row for row in page)
        if cursor is None:
            return seen
        # A page is full until the last, and its cursor names its last sample.
        assert len(page) == limit
        assert cursor == (_minute(page[-1]["created_at"]), page[-1]["id"])
    raise AssertionError("the pages never ended")


async def _ordered(pool, experiment_id: str, **where) -> list[str]:
    """The samples newest minute first, then by rank: the order the pages must follow."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, created_at, shadow_request_id, experiment_version, shadow_status "
            "FROM experiment_results WHERE experiment_id = $1",
            experiment_id,
        )
    kept = [row for row in rows if all(row[name] == value for name, value in where.items())]
    kept.sort(key=lambda row: (_minute(row["created_at"]), _rank(row["id"]), row["id"]))
    return [row["shadow_request_id"] for row in reversed(kept)]


async def test_samples_page_by_minute_then_rank_through_every_sample_once(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    # Written in this order, so row ids follow it and times do not. Minute 3
    # holds seven samples, two of them in one microsecond.
    offsets = [
        timedelta(minutes=minute, seconds=second, microseconds=micro)
        for minute, second, micro in (
            (3, 5, 0),
            (1, 59, 999999),
            (3, 5, 0),
            (2, 0, 0),
            (3, 59, 1),
            (1, 0, 0),
            (3, 30, 0),
            (2, 30, 0),
            (3, 0, 0),
            (2, 59, 999999),
            (3, 12, 0),
            (3, 45, 0),
            (0, 10, 0),
        )
    ]
    await _write_at(store, pool, experiment_id, offsets, fields=lambda _i: {"primary": _ok(10)})

    expected = await _ordered(pool, experiment_id)
    by_time = [f"shd-{i}" for i in sorted(range(len(offsets)), key=lambda i: (offsets[i], i))]
    # Within a minute the order is the rank's: not time order, nor row id order.
    assert expected != by_time[::-1]
    assert sorted(expected) == sorted(by_time)
    for limit in range(1, len(offsets) + 2):
        assert await _by_minute(store, experiment_id, since=HOUR, limit=limit) == expected, limit
    # Exact time order is still Admin's.
    admin, _ = await store.list_samples(experiment_id, since=HOUR, limit=50)
    assert [row["shadow_request_id"] for row in admin] == by_time[::-1]


async def test_samples_by_minute_narrow_by_outcome_version_and_window(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    offsets = [timedelta(minutes=1, seconds=second) for second in (5, 20, 35, 50)] + [
        timedelta(minutes=2, seconds=second) for second in (1, 15, 30, 45, 59)
    ]

    def fields(index: int) -> dict:
        failed = index % 2 == 1
        return {
            "version": 1 + index % 3 // 2,
            "primary": _ok(10),
            "shadow": _shadow("error" if failed else "ok", latency=12),
        }

    await _write_at(store, pool, experiment_id, offsets, fields=fields)

    failed = await _ordered(pool, experiment_id, shadow_status="error")
    assert await _by_minute(store, experiment_id, since=HOUR, limit=1, outcome="shadow_failed") == (
        failed
    )
    second = await _ordered(pool, experiment_id, experiment_version=2)
    assert await _by_minute(store, experiment_id, since=HOUR, limit=2, version=2) == second
    # A window that starts within a minute keeps only that minute's later samples.
    since = HOUR + timedelta(minutes=1, seconds=30)
    later = [
        sample
        for sample in await _ordered(pool, experiment_id)
        if offsets[int(sample.removeprefix("shd-"))] >= since - HOUR
    ]
    assert len(later) == 7
    for limit in (1, 3, 50):
        assert await _by_minute(store, experiment_id, since=since, limit=limit) == later
    with pytest.raises(ValueError):
        await store.list_samples_by_minute(experiment_id, rank=_rank, since=HOUR, outcome="no")


async def test_only_a_page_that_orders_a_minute_past_the_limit_is_refused(world, monkeypatch):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    monkeypatch.setattr(experiment_store, "MAX_MINUTE_SAMPLES", 4)
    # Minute 3 holds two samples, minute 2 five (two of whose shadows failed)
    # and minute 1 one.
    offsets = [
        *(timedelta(minutes=3, seconds=second) for second in (10, 40)),
        *(timedelta(minutes=2, seconds=second) for second in (5, 15, 25, 35, 45)),
        timedelta(minutes=1, seconds=30),
    ]
    await _write_at(
        store,
        pool,
        experiment_id,
        offsets,
        fields=lambda i: {
            "primary": _ok(10),
            "shadow": _shadow("error" if i in (3, 5) else "ok", latency=12),
        },
    )
    full = HOUR + timedelta(minutes=2)
    newest = (await _ordered(pool, experiment_id))[:2]

    def read(**paging):
        return store.list_samples_by_minute(experiment_id, rank=_rank, since=HOUR, **paging)

    # Minute 3's pages come, though the row after them is minute 2's.
    page, cursor = await read(limit=2)
    assert [row["shadow_request_id"] for row in page] == newest
    assert cursor is not None
    first, cursor = await read(limit=1)
    second, cursor = await read(limit=1, before=cursor)
    assert [row["shadow_request_id"] for row in first + second] == newest
    # The next page has to order minute 2, and so does any larger first page.
    with pytest.raises(MinuteSampleLimitReached) as refused:
        await read(limit=1, before=cursor)
    assert (refused.value.minute, refused.value.most) == (full, 4)
    for limit in (3, 50):
        with pytest.raises(MinuteSampleLimitReached):
            await read(limit=limit)
    # As does a cursor within minute 2, whose minute is read whole.
    async with pool.acquire() as conn:
        within = await conn.fetchval(
            "SELECT max(id) FROM experiment_results "
            "WHERE experiment_id = $1 AND created_at >= $2 AND created_at < $3",
            experiment_id,
            full,
            full + timedelta(minutes=1),
        )
    with pytest.raises(MinuteSampleLimitReached):
        await read(limit=1, before=(full, within))
    # Narrowed to fewer of minute 2's samples, or to a window after it, every page comes.
    failed = await _ordered(pool, experiment_id, shadow_status="error")
    assert len(failed) == 2
    assert await _by_minute(store, experiment_id, since=HOUR, limit=1, outcome="shadow_failed") == (
        failed
    )
    later = HOUR + timedelta(minutes=3)
    assert await _by_minute(store, experiment_id, since=later, limit=1) == newest


async def _fill_minute(pool, experiment_id: str, minute: datetime, first: int, last: int) -> None:
    """Samples *first* to *last* spread over *minute*, written in one statement."""
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO experiment_results (created_at, experiment_id, experiment_version, "
            "variant_kind, shadow_request_id, source_model, surface) "
            "SELECT $2::timestamptz + (g % 60000) * interval '1 millisecond', $1, 1, "
            "'engine', 'shd-' || g, 'model-a', 'chat' FROM generate_series($3::int, $4::int) AS g",
            experiment_id,
            minute,
            first,
            last,
        )


async def test_a_minute_at_the_limit_pages_whole_and_one_sample_more_is_refused(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id = f"t-{tag}"
    minute = HOUR + timedelta(minutes=5)
    await _fill_minute(pool, experiment_id, minute, 1, MAX_MINUTE_SAMPLES)

    seen = await _by_minute(store, experiment_id, since=HOUR, limit=MAX_PAGE_SIZE)
    assert len(seen) == MAX_MINUTE_SAMPLES
    assert seen == await _ordered(pool, experiment_id)

    await _fill_minute(pool, experiment_id, minute, MAX_MINUTE_SAMPLES + 1, MAX_MINUTE_SAMPLES + 1)
    with pytest.raises(MinuteSampleLimitReached) as refused:
        await store.list_samples_by_minute(experiment_id, rank=_rank, since=HOUR, limit=1)
    assert refused.value.minute == minute


async def test_spend_counts_the_utc_day_since_the_experiment_was_created(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    current, recreated = f"t-{tag}", f"t-again-{tag}"
    midnight = datetime(2026, 12, 1, tzinfo=UTC)
    rows = [
        (current, "yesterday", midnight - timedelta(minutes=30), "0.7"),
        (current, "today", midnight + timedelta(minutes=30), "0.5"),
        (current, "today-declined", midnight + timedelta(minutes=40), None),
        (recreated, "old-experiment", midnight + timedelta(minutes=10), "0.9"),
        (recreated, "new-experiment", midnight + timedelta(hours=2), "0.25"),
    ]
    for experiment_id, shadow_id, at, cost in rows:
        if cost is None:
            await store.record(_sample(experiment_id, shadow_id, decline_reason="cap_full"))
        else:
            await store.record(_sample(experiment_id, shadow_id, shadow=_shadow(cost_usd=cost)))
        await _stamp(pool, experiment_id, shadow_id, at)

    spend = await store.spend_today(
        {
            current: midnight - timedelta(days=3),
            recreated: midnight + timedelta(hours=1),
            f"t-idle-{tag}": midnight,
        },
        now=midnight + timedelta(hours=12),
    )

    assert spend[current].cost_usd == Decimal("0.5") and spend[current].copied == 1
    assert spend[recreated].cost_usd == Decimal("0.25")
    assert f"t-idle-{tag}" not in spend
    assert await store.spend_today({}) == {}


async def test_retention_removes_expired_rows_and_those_of_deleted_experiments(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    live, deleted = f"t-live-{tag}", f"t-deleted-{tag}"
    now = datetime.now(UTC)
    for experiment_id, shadow_id, age in (
        (live, "old", timedelta(days=40)),
        (live, "new", timedelta(hours=2)),
        (deleted, "settled", timedelta(hours=2)),
        (deleted, "in-flight", timedelta(minutes=5)),
    ):
        await store.record(_sample(experiment_id, shadow_id, shadow=_shadow()))
        await _stamp(pool, experiment_id, shadow_id, now - age)

    async def unknown():
        return None

    await retention_job(pool, lambda: 30, unknown)
    assert await _row(pool, live, "old") is None
    # Without the list of experiments, no experiment's rows are taken for orphans.
    assert await _row(pool, deleted, "settled") is not None

    async def listed():
        return {live}

    await retention_job(pool, lambda: 30, listed)
    assert await _row(pool, live, "new") is not None
    assert await _row(pool, deleted, "settled") is None
    # Rows younger than the grace period may belong to copies still finishing.
    assert await _row(pool, deleted, "in-flight") is not None
    assert {live, deleted} <= await result_experiment_ids(pool)
    assert await purge_expired(pool, retention_days=30) == 0


async def test_deleting_an_experiments_results_takes_them_all(world):
    pool, tag, _ = world
    store = ExperimentStore(pool, fence_secret=SECRET)
    experiment_id, other = f"t-{tag}", f"t-other-{tag}"
    for index in range(3):
        await store.record(_sample(experiment_id, f"shd-{index}", shadow=_shadow()))
    await store.record(_sample(other, "shd-0", shadow=_shadow()))

    assert await store.delete_experiment_results(experiment_id) is True

    assert experiment_id not in await result_experiment_ids(pool)
    assert await _row(pool, other, "shd-0") is not None
