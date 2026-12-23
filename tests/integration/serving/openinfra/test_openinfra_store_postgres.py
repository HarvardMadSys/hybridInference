"""OpenInfra's SQL against PostgreSQL: snapshots in, documents and rollups out."""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from serving.openinfra import dashboard, store
from serving.openinfra.wire import IngestError, parse_snapshot
from tests.fixtures import postgres
from tests.fixtures.openinfra_store import (
    TABLES,
    body,
    engine,
)

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

#: A time on a 20-minute and an hour boundary, so buckets line up with it.
T0 = 1_800_000_000_000
MINUTE = 60_000


@pytest_asyncio.fixture
async def pool():
    pool = await postgres.create_pool(min_size=1, max_size=2)
    async with pool.acquire() as conn:
        await conn.execute(f"TRUNCATE {', '.join(TABLES)}")
    try:
        yield pool
    finally:
        async with pool.acquire() as conn:
            await conn.execute(f"TRUNCATE {', '.join(TABLES)}")
        await pool.close()


async def ingest(pool, payload: dict, now: int) -> None:
    async with pool.acquire() as conn:
        await store.SnapshotWrite(parse_snapshot(payload), now).apply(conn)


async def fetch(pool, sql: str, *args):
    async with pool.acquire() as conn:
        return [dict(row) for row in await conn.fetch(sql, *args)]


async def delete_samples(conn) -> None:
    """Delete every sample, so a history that still has points read them from the rollups."""
    for table in ("openinfra_gpu_samples", "openinfra_engine_samples", "openinfra_cpu_samples"):
        await conn.execute(f"DELETE FROM {table}")


async def test_a_snapshot_lands_in_the_live_rows_and_one_sample_per_bucket(pool):
    payload = body(
        hostname="host-a",
        region="lab",
        metadata={"rack": 3},
        gpus=[
            {"index": 0, "name": "Test GPU", "utilization_pct": 40, "memory_total_mb": 1000},
            {"index": 1, "utilization_pct": "60", "temperature_c": 90},
        ],
        engines=[engine(num_queue_reqs=5, gen_throughput=100.5)],
    )
    await ingest(pool, payload, T0)
    # A second flush in the same second updates the live rows only.
    payload["gpus"][0]["utilization_pct"] = 45
    await ingest(pool, payload, T0 + 500)

    async with pool.acquire() as conn:
        nodes, gpus, engines = await store.load_snapshot(conn, now=T0 + 500)
    assert [(n["id"], n["hostname"], n["region"], n["status"]) for n in nodes] == [
        ("node-a", "host-a", "lab", "online")
    ]
    assert json.loads(nodes[0]["metadata"]) == {"rack": 3}
    assert [(g["id"], g["utilization_pct"], g["status"]) for g in gpus] == [
        ("node-a:0", 45.0, "online"),
        ("node-a:1", 60.0, "degraded"),
    ]
    assert engines[0]["id"] == "chat-a"
    assert engines[0]["gen_throughput"] == 100.5
    assert engines[0]["created_at"] == T0
    assert engines[0]["last_seen_at"] == T0 + 500

    samples = await fetch(pool, "SELECT gpu_id, ts, utilization_pct FROM openinfra_gpu_samples")
    assert sorted((s["gpu_id"], s["ts"], s["utilization_pct"]) for s in samples) == [
        ("node-a:0", T0, 40.0),
        ("node-a:1", T0, 60.0),
    ]
    assert len(await fetch(pool, "SELECT 1 FROM openinfra_engine_samples")) == 1
    assert len(await fetch(pool, "SELECT 1 FROM openinfra_cpu_samples")) == 1

    # The next second takes a sample again.
    await ingest(pool, payload, T0 + 1_000)
    assert len(await fetch(pool, "SELECT 1 FROM openinfra_gpu_samples")) == 4


async def test_samples_are_stored_when_the_reporter_took_them(pool):
    # Two snapshots a second apart by the reporter's clock, the first delayed
    # on the way: by the gateway's clock both arrive in the same second.
    first = {**body(), "ts": T0 + 100}
    second = {**body(), "ts": T0 + 1_100}
    await ingest(pool, first, T0 + 1_050)
    await ingest(pool, second, T0 + 1_150)

    samples = await fetch(pool, "SELECT bucket, ts FROM openinfra_gpu_samples ORDER BY ts")
    assert samples == [
        {"bucket": T0 // 1_000, "ts": T0 + 100},
        {"bucket": T0 // 1_000 + 1, "ts": T0 + 1_100},
    ]
    # Whether a host is online is the gateway's clock alone.
    nodes = await fetch(pool, "SELECT last_seen_at FROM openinfra_nodes")
    assert nodes == [{"last_seen_at": T0 + 1_150}]


@pytest.mark.parametrize("sent", [T0 - 61_000, T0 + 61_000, 1])
async def test_a_reporter_clock_that_is_off_gives_way_to_the_gateways(pool, sent):
    await ingest(pool, {**body(), "ts": sent}, T0)
    samples = await fetch(pool, "SELECT ts FROM openinfra_cpu_samples")
    assert samples == [{"ts": T0}]


async def test_a_skewed_reporter_keeps_its_request_events(pool):
    """Events share the reporter's clock: bounded by it, and moved with the samples."""
    ahead = 5 * MINUTE  # the reporter's clock is five minutes fast
    events = [{"ts": T0 + ahead - 2_000, "input_len": 1}, {"input_len": 2}]
    payload = {**body(engines=[engine(requests=events)]), "ts": T0 + ahead}
    async with pool.acquire() as conn:
        write = store.SnapshotWrite(parse_snapshot(payload), T0)
        await write.apply(conn)
    rows = await fetch(pool, "SELECT ts, input_len FROM openinfra_request_events ORDER BY ts")
    # Stored on the gateway's time, as the samples are.
    assert rows == [{"ts": T0 - 2_000, "input_len": 1}, {"ts": T0, "input_len": 2}]
    assert await fetch(pool, "SELECT ts FROM openinfra_cpu_samples") == [{"ts": T0}]
    assert write.requests_dropped == 0


async def test_request_events_outside_their_bounds_are_dropped(pool):
    events = [
        {"ts": T0 - 16 * MINUTE, "input_len": 1},  # too old: its week may be archived
        {"ts": T0 - 14 * MINUTE, "input_len": 2},
        {"input_len": 3},  # no time: the snapshot's
        {"ts": T0 + 2 * MINUTE, "input_len": 4},  # from the future
    ]
    payload = {**body(engines=[engine(requests=events)]), "ts": T0}
    async with pool.acquire() as conn:
        write = store.SnapshotWrite(parse_snapshot(payload), T0 + 500)
        await write.apply(conn)
    rows = await fetch(
        pool, "SELECT ts, input_len FROM openinfra_request_events ORDER BY input_len"
    )
    assert rows == [{"ts": T0 - 14 * MINUTE, "input_len": 2}, {"ts": T0, "input_len": 3}]
    assert write.requests_dropped == 2


async def test_absent_identity_keeps_what_was_stored_and_metrics_are_replaced(pool):
    await ingest(
        pool,
        body(
            region="lab",
            gpus=[{"index": 0, "uuid": "GPU-1", "memory_total_mb": 1000, "power_w": 300}],
            engines=[engine(model_name="org/model", num_queue_reqs=7)],
        ),
        T0,
    )
    await ingest(
        pool,
        body(gpus=[{"index": 0, "utilization_pct": 5}], engines=[engine()]),
        T0 + 6_000,
    )
    async with pool.acquire() as conn:
        nodes, gpus, engines = await store.load_snapshot(conn, now=T0 + 6_000)
    assert nodes[0]["region"] == "lab"
    assert nodes[0]["hostname"] == "node-a"
    gpu = gpus[0]
    assert (gpu["uuid"], gpu["memory_total_mb"]) == ("GPU-1", 1000.0)
    assert gpu["power_w"] is None
    assert engines[0]["num_queue_reqs"] is None
    assert engines[0]["model_name"] == "org/model"


async def test_whatever_stops_reporting_reads_as_offline(pool):
    await ingest(pool, body(engines=[engine()]), T0)
    async with pool.acquire() as conn:
        fresh = await store.load_snapshot(conn, now=T0 + store.STALE_MS)
        stale = await store.load_snapshot(conn, now=T0 + store.STALE_MS + 1)
    assert {row["status"] for rows in fresh for row in rows} == {"online"}
    assert {row["status"] for rows in stale for row in rows} == {"offline"}


async def test_prometheus_text_with_two_models_gives_two_engines(pool):
    text = "\n".join(
        [
            "# HELP sglang:num_running_reqs running",
            'sglang:num_running_reqs{model_name="m-one",tp_rank="0"} 3',
            'sglang:num_running_reqs{model_name="m-two",tp_rank="0"} 4',
            'sglang:num_queue_reqs{model_name="m-one"} 1',
        ]
    )
    payload = {
        "node": {"id": "node-a"},
        "sglang": {"server": {"id": "multi", "node_id": "node-a"}, "prometheus": text},
    }
    await ingest(pool, payload, T0)
    rows = await fetch(
        pool,
        "SELECT id, name, model_name, num_running_reqs, num_queue_reqs "
        "FROM openinfra_engines ORDER BY id",
    )
    assert rows == [
        {
            "id": "multi:m-one",
            "name": "multi:m-one",
            "model_name": "m-one",
            "num_running_reqs": 3.0,
            "num_queue_reqs": 1.0,
        },
        {
            "id": "multi:m-two",
            "name": "multi:m-two",
            "model_name": "m-two",
            "num_running_reqs": 4.0,
            "num_queue_reqs": None,
        },
    ]


async def test_an_engine_without_metrics_writes_nothing(pool):
    payload = body(engines=[{"server": {"id": "empty"}}])
    with pytest.raises(IngestError, match="metrics or prometheus"):
        await ingest(pool, payload, T0)
    assert await fetch(pool, "SELECT 1 FROM openinfra_nodes") == []


async def test_served_totals_integrate_rates_over_the_sample_spacing(pool):
    # Ten samples 6 s apart: 60 requests/min, 100 decode, 50 prefill and
    # 30 cached-prefill tokens/s each.
    for i in range(10):
        await ingest(
            pool,
            body(
                engines=[
                    engine(
                        req_per_min=60, gen_throughput=100, prefill_tps=50, cached_prefill_tps=30
                    )
                ]
            ),
            T0 + i * 6_000,
        )
    async with pool.acquire() as conn:
        served = await store.load_served(conn, now=T0 + 60_000)
    hour = served["hour"]
    # 10 samples x 6 s = 60 s: 60 requests, 6000 decode, 3000 prefill, 1800 cached.
    assert hour == {
        "reqs": 60.0,
        "cache_tokens": 1800,
        "prefill_tokens": 3000,
        "decode_tokens": 6000,
    }
    # No rollups yet: the day falls back to the samples.
    assert served["day"] == hour
    assert served["servers"] == [{"id": "chat-a", "name": "chat-model", "hour": hour, "day": hour}]


@pytest.mark.parametrize("spacing", [1_000, 5_000, 20_000])
async def test_the_hour_counts_nothing_while_an_engine_was_stopped(pool, spacing):
    # Five minutes of samples, forty minutes stopped, five minutes again, at 60
    # requests a minute, however often the reporter flushes.
    count = 5 * MINUTE // spacing
    async with pool.acquire() as conn:
        await store.SnapshotWrite(
            parse_snapshot(body(engines=[engine(req_per_min=60, gen_throughput=100)])), T0
        ).apply(conn)
        for start in (T0, T0 + 45 * MINUTE):
            await conn.execute(
                "INSERT INTO openinfra_engine_samples "
                "(engine_id, bucket, ts, req_per_min, gen_throughput) "
                "SELECT 'chat-a', t / 1000, t, 60, 100 "
                "FROM generate_series($1::bigint, $2::bigint, $3::bigint) t "
                "ON CONFLICT DO NOTHING",
                start,
                start + (count - 1) * spacing,
                spacing,
            )
        served = await store.load_served(conn, now=T0 + 50 * MINUTE)
    # Ten minutes, and at most two spacings more where the engine stopped.
    extra = 2 * spacing / 1_000
    assert 600 <= served["hour"]["reqs"] <= 600 + extra
    assert 60_000 <= served["hour"]["decode_tokens"] <= 60_000 + extra * 100


async def test_a_sample_without_prefill_tps_is_estimated_from_its_cached_rate(pool):
    await ingest(pool, body(engines=[engine(cached_prefill_tps=30, cache_hit_rate=0.75)]), T0)
    async with pool.acquire() as conn:
        served = await store.load_served(conn, now=T0 + 1_000)
    # One sample counts one second: 30 x (0.25 / 0.75) = 10 tokens/s.
    assert served["hour"]["prefill_tokens"] == 10
    assert served["hour"]["cache_tokens"] == 30


async def test_a_history_point_is_the_mean_of_its_samples(pool):
    for offset, util in ((0, 10), (30_000, 20), (60_000, 30)):
        await ingest(
            pool,
            body(
                gpus=[
                    {
                        "index": 0,
                        "utilization_pct": util,
                        "memory_used_mb": 50,
                        "memory_total_mb": 200,
                    }
                ],
                engines=[engine(num_running_reqs=util)],
                cpu={"cpu_util_pct": util},
            ),
            T0 + offset,
        )
    async with pool.acquire() as conn:
        history = await store.load_history(conn, 2, now=T0 + 90_000)
    assert history["grain_ms"] == store.GRAIN_1M
    # A point is at its minute's start.
    assert [(r["ts"], r["utilization_pct"], r["memory_pct"]) for r in history["gpu"]] == [
        (T0, 15.0, 25.0),
        (T0 + 60_000, 30.0, 25.0),
    ]
    assert [(r["server_id"], r["running"]) for r in history["sglang"]] == [
        ("chat-a", 15.0),
        ("chat-a", 30.0),
    ]
    assert [r["cpu_util_pct"] for r in history["cpu"]] == [15.0, 30.0]
    assert history["gpu"][0]["node_id"] == "node-a"
    assert history["gpu"][0]["gpu_index"] == 0


async def test_a_history_at_a_chosen_grain(pool):
    for second in range(3):
        await ingest(
            pool,
            body(gpus=[{"index": 0, "utilization_pct": second}], engines=[engine()]),
            T0 + second * 1_000,
        )
    async with pool.acquire() as conn:
        seconds = await store.load_history(conn, 2, grain=1_000, now=T0 + 3_000)
        # No rollups yet: an hour's point is computed from the samples, an hour apart.
        hours = await store.load_history(conn, 2, grain=store.GRAIN_1H, now=T0 + 3_000)
    assert seconds["grain_ms"] == 1_000
    assert [(r["ts"], r["utilization_pct"]) for r in seconds["gpu"]] == [
        (T0, 0.0),
        (T0 + 1_000, 1.0),
        (T0 + 2_000, 2.0),
    ]
    assert hours["grain_ms"] == store.GRAIN_1H
    assert [(r["ts"], r["utilization_pct"]) for r in hours["gpu"]] == [
        (store.bucket_start(T0, store.GRAIN_1H), 1.0)
    ]


async def test_fifteen_minutes_are_drawn_five_seconds_apart(pool):
    for second in range(12):
        await ingest(
            pool,
            body(gpus=[{"index": 0, "utilization_pct": second}], engines=[engine()]),
            T0 + second * 1_000,
        )
    async with pool.acquire() as conn:
        history = await store.load_history(conn, 0.25, now=T0 + 12_000)
    assert history["grain_ms"] == 5_000
    assert [(r["ts"], r["utilization_pct"]) for r in history["gpu"]] == [
        (T0, 2.0),
        (T0 + 5_000, 7.0),
        (T0 + 10_000, 10.5),
    ]


async def test_rollups_keep_the_means_of_their_samples_and_the_rate_sums(pool):
    # Two 20-minute buckets: three samples in the first, one in the second.
    for offset, running in ((0, 1), (6_000, 2), (19 * MINUTE, 3), (20 * MINUTE, 9)):
        await ingest(
            pool,
            body(
                gpus=[{"index": 0, "utilization_pct": running * 10}],
                engines=[engine(num_running_reqs=running, req_per_min=6, gen_throughput=10)],
            ),
            T0 + offset,
        )
    now = T0 + 21 * MINUTE
    async with pool.acquire() as conn:
        await store.refresh_rollups(conn, now)
        await store.refresh_rollups(conn, now)  # idempotent

    rows = await fetch(
        pool,
        "SELECT grain, bucket_ts, samples, running, reqs_sum, decode_tps_sum "
        "FROM openinfra_engine_rollups ORDER BY grain, bucket_ts",
    )
    assert rows == [
        {
            "grain": store.GRAIN_20M,
            "bucket_ts": T0,
            "samples": 3,
            "running": 2.0,
            "reqs_sum": 18.0,
            "decode_tps_sum": 30.0,
        },
        {
            "grain": store.GRAIN_20M,
            "bucket_ts": T0 + 20 * MINUTE,
            "samples": 1,
            "running": 9.0,
            "reqs_sum": 6.0,
            "decode_tps_sum": 10.0,
        },
        {
            "grain": store.GRAIN_1H,
            "bucket_ts": T0,
            "samples": 4,
            # Its 20-minute rollups' means, weighted by their samples.
            "running": 3.75,
            "reqs_sum": 24.0,
            "decode_tps_sum": 40.0,
        },
    ]
    gpu_rows = await fetch(
        pool,
        "SELECT grain, bucket_ts, samples, utilization_pct FROM openinfra_gpu_rollups "
        "WHERE grain = $1 ORDER BY bucket_ts",
        store.GRAIN_20M,
    )
    assert [(r["samples"], r["utilization_pct"]) for r in gpu_rows] == [(3, 20.0), (1, 90.0)]
    cpu_rows = await fetch(
        pool,
        "SELECT samples FROM openinfra_cpu_rollups WHERE grain = $1 ORDER BY bucket_ts",
        store.GRAIN_20M,
    )
    assert [r["samples"] for r in cpu_rows] == [3, 1]

    async with pool.acquire() as conn:
        history = await store.load_history(conn, 24, now=now)
        served = await store.load_served(conn, now=now)
    assert history["grain_ms"] == store.GRAIN_20M
    assert [(r["ts"], r["running"]) for r in history["sglang"]] == [
        (T0, 2.0),
        (T0 + 20 * MINUTE, 9.0),
    ]
    # Each bucket's mean rate times its part of the window: the first bucket's
    # 20 minutes (6 requests/min -> 120) and the second's one minute so far (6).
    assert served["day"]["reqs"] == 126.0
    assert served["day"]["decode_tokens"] == 12_600


async def test_ttft_is_weighed_by_the_requests_that_began_answering(pool):
    """A sample's mean is over the requests its ``ttft_n`` counts, so a bucket weighs it by them."""
    # In the first 20 minutes, three fast first tokens in one second, a slower
    # one in the next, a slow one, and a second without any; in the next, a
    # time sent without a count, which weighs one request.
    for offset, ttft, n in (
        (0, 0.2, 3),
        (1_000, 0.4, 1),
        (2_000, 20, 1),
        (3_000, None, None),
        (20 * MINUTE, 2.0, None),
    ):
        await ingest(pool, body(engines=[engine(ttft_avg_s=ttft, ttft_n=n)]), T0 + offset)
    now = T0 + 21 * MINUTE
    async with pool.acquire() as conn:
        minutes = await store.load_history(conn, 2, now=now)
        await store.refresh_rollups(conn, now)
        # The second refresh computes the hour from its 20-minute rollups.
        await store.refresh_rollups(conn, now)
        twenty = await store.load_history(conn, 24, now=now)
    samples = await fetch(pool, "SELECT ttft_n FROM openinfra_engine_samples ORDER BY ts")
    assert [r["ttft_n"] for r in samples] == [3, 1, 1, None, None]
    # (3 * 0.2 + 0.4 + 20) / 5, where weighing each second once gives (0.2 + 0.4 + 20) / 3.
    for history in (minutes, twenty):
        assert [(r["ts"], r["ttft_avg_s"], r["ttft_n"]) for r in history["sglang"]] == [
            (T0, pytest.approx(4.2), 5),
            (T0 + 20 * MINUTE, pytest.approx(2.0), 1),
        ]
    hour = await fetch(
        pool,
        "SELECT samples, ttft_avg_s, ttft_n FROM openinfra_engine_rollups WHERE grain = $1",
        store.GRAIN_1H,
    )
    # (5 * 4.2 + 1 * 2) / 6.
    assert hour == [{"samples": 5, "ttft_avg_s": pytest.approx(23 / 6), "ttft_n": 6}]


async def test_a_ttft_sent_without_a_count_weighs_one_request(pool):
    """As every sample did before reporters sent the count, and as one read from the logs does."""
    # Three fast first tokens and a second without one in the first 20 minutes,
    # one slow first token in the next.
    for offset, ttft in ((0, 0.2), (1_000, 0.2), (2_000, 0.2), (3_000, None), (20 * MINUTE, 20)):
        await ingest(pool, body(engines=[engine(ttft_avg_s=ttft)]), T0 + offset)
    now = T0 + 21 * MINUTE
    async with pool.acquire() as conn:
        minutes = await store.load_history(conn, 2, now=now)
        await store.refresh_rollups(conn, now)
        # The second refresh computes the hour from its 20-minute rollups.
        await store.refresh_rollups(conn, now)
        twenty = await store.load_history(conn, 24, now=now)
    assert [(r["ts"], r["ttft_avg_s"], r["ttft_n"]) for r in minutes["sglang"]] == [
        (T0, pytest.approx(0.2), 3),
        (T0 + 20 * MINUTE, 20.0, 1),
    ]
    assert [(r["ts"], r["ttft_n"]) for r in twenty["sglang"]] == [
        (T0, 3),
        (T0 + 20 * MINUTE, 1),
    ]
    hour = await fetch(
        pool,
        "SELECT samples, ttft_avg_s, ttft_n FROM openinfra_engine_rollups WHERE grain = $1",
        store.GRAIN_1H,
    )
    # (3 * 0.2 + 1 * 20) / 4, where weighing by samples would give (4 * 0.2 + 20) / 5.
    assert hour == [{"samples": 5, "ttft_avg_s": pytest.approx(5.15), "ttft_n": 4}]


async def test_an_hour_with_a_rollup_from_before_the_count_weighs_by_samples(pool):
    for offset, ttft in ((0, 0.2), (1_000, 0.2), (2_000, 0.2), (3_000, None), (20 * MINUTE, 20)):
        await ingest(pool, body(engines=[engine(ttft_avg_s=ttft)]), T0 + offset)
    async with pool.acquire() as conn:
        await store.refresh_rollups(conn, T0 + 21 * MINUTE)
        await conn.execute(
            "UPDATE openinfra_engine_rollups SET ttft_n = NULL WHERE grain = $1 AND bucket_ts = $2",
            store.GRAIN_20M,
            T0,
        )
        await conn.execute(store._HOURLY_FROM_20M["engine"], store.GRAIN_1H, store.GRAIN_20M, T0)
    hour = await fetch(
        pool,
        "SELECT ttft_avg_s, ttft_n FROM openinfra_engine_rollups WHERE grain = $1",
        store.GRAIN_1H,
    )
    assert hour == [{"ttft_avg_s": pytest.approx(4.16), "ttft_n": None}]


async def test_a_long_window_at_a_fine_grain_is_drawn_from_the_twenty_minute_rollups(pool):
    # Three samples in one 20-minute bucket, one in the next.
    for offset, running in ((0, 1), (6_000, 2), (19 * MINUTE, 3), (20 * MINUTE, 9)):
        await ingest(
            pool,
            body(
                gpus=[{"index": 0, "utilization_pct": running}],
                engines=[engine(num_running_reqs=running)],
                cpu={"cpu_util_pct": running},
            ),
            T0 + offset,
        )
    now = T0 + 21 * MINUTE
    async with pool.acquire() as conn:
        await store.refresh_rollups(conn, now)
        await delete_samples(conn)
        history = await store.load_history(conn, 168, grain=300_000, now=now)
    assert history["grain_ms"] == store.GRAIN_20M
    points = [(T0, 2.0), (T0 + 20 * MINUTE, 9.0)]
    assert [(r["ts"], r["utilization_pct"]) for r in history["gpu"]] == points
    assert [(r["ts"], r["running"]) for r in history["sglang"]] == points
    assert [(r["ts"], r["cpu_util_pct"]) for r in history["cpu"]] == points


async def test_a_multiple_of_a_rollup_grain_weighs_its_rollups_as_an_hour_does(pool):
    # 20-minute buckets of three samples at T0, one 20 minutes later and one an
    # hour later; three requests began answering in the first, one in each other.
    for offset, running, ttft, n in (
        (0, 1, 0.2, 3),
        (6_000, 2, None, None),
        (19 * MINUTE, 3, None, None),
        (20 * MINUTE + 1_000, 5, 2.0, 1),
        (60 * MINUTE, 9, 20.0, 1),
    ):
        await ingest(
            pool,
            body(
                gpus=[{"index": 0, "utilization_pct": running}],
                engines=[engine(num_running_reqs=running, ttft_avg_s=ttft, ttft_n=n)],
                cpu={"cpu_util_pct": running},
            ),
            T0 + offset,
        )
    now = T0 + 61 * MINUTE
    async with pool.acquire() as conn:
        await store.refresh_rollups(conn, now)
        await delete_samples(conn)
        # Two hours from the hourly rollups, 40 minutes from the 20-minute ones.
        hours = await store.load_history(conn, 168, grain=2 * store.GRAIN_1H, now=now)
        forty = await store.load_history(conn, 168, grain=40 * MINUTE, now=now)
    # Each point weighs its rollups by their samples, and the time to first
    # token by the requests: (3 * 2 + 5 + 9) / 5 and (3 * 0.2 + 2 + 20) / 5.
    assert hours["grain_ms"] == 2 * store.GRAIN_1H
    assert [(r["ts"], r["running"], r["ttft_avg_s"], r["ttft_n"]) for r in hours["sglang"]] == [
        (T0, pytest.approx(4.0), pytest.approx(4.52), 5)
    ]
    assert [(r["ts"], r["utilization_pct"]) for r in hours["gpu"]] == [(T0, pytest.approx(4.0))]
    assert [(r["ts"], r["cpu_util_pct"]) for r in hours["cpu"]] == [(T0, pytest.approx(4.0))]
    assert hours["gpu"][0]["gpu_id"] == "node-a:0"
    assert hours["sglang"][0]["server_id"] == "chat-a"
    assert forty["grain_ms"] == 40 * MINUTE
    assert [(r["ts"], r["running"], r["ttft_avg_s"], r["ttft_n"]) for r in forty["sglang"]] == [
        (T0, pytest.approx(2.75), pytest.approx(0.65), 4),
        (T0 + 40 * MINUTE, 9.0, 20.0, 1),
    ]


async def test_a_long_window_without_rollups_reads_only_its_last_day_of_samples(pool):
    now = T0
    for at, value in ((now - 30 * 60 * MINUTE, 10), (now - 60 * MINUTE, 30)):
        await ingest(
            pool,
            body(
                gpus=[{"index": 0, "utilization_pct": value}],
                engines=[engine(num_running_reqs=value)],
            ),
            at,
        )
    async with pool.acquire() as conn:
        fine = await store.load_history(conn, 168, grain=300_000, now=now)
        own = await store.load_history(conn, 168, now=now)
        # An administrator's export reads the samples of every day it covers.
        export = await dashboard.build_export(conn, 2, grain=store.GRAIN_1M, now=now)
    assert fine["grain_ms"] == 300_000
    assert [(r["ts"], r["utilization_pct"]) for r in fine["gpu"]] == [(now - 60 * MINUTE, 30.0)]
    assert own["grain_ms"] == store.GRAIN_1M
    assert [(r["ts"], r["running"]) for r in own["sglang"]] == [(now - 60 * MINUTE, 30.0)]
    assert [(r["ts"], r["utilization_pct"]) for r in export["history"]["gpu"]] == [
        (now - 30 * 60 * MINUTE, 10.0),
        (now - 60 * MINUTE, 30.0),
    ]


async def test_a_history_from_the_samples_groups_them_with_more_memory_for_its_read(pool):
    await ingest(pool, body(), T0)
    async with pool.acquire() as conn:
        before = await conn.fetchval("SHOW work_mem")
        # As the routes read it: one read-only transaction.
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            history = await store.load_history(conn, 2, now=T0 + MINUTE)
            assert await conn.fetchval("SHOW work_mem") == store.HISTORY_WORK_MEM
        assert await conn.fetchval("SHOW work_mem") == before
    assert [r["ts"] for r in history["gpu"]] == [T0]


async def test_a_late_flush_is_counted_by_the_next_refresh(pool):
    await ingest(pool, body(engines=[engine(req_per_min=6)]), T0)
    async with pool.acquire() as conn:
        await store.refresh_rollups(conn, T0 + 21 * MINUTE)
    # A flush stamped in the first bucket that committed after its refresh.
    await ingest(pool, body(engines=[engine(req_per_min=6)]), T0 + 12_000)
    async with pool.acquire() as conn:
        await store.refresh_rollups(conn, T0 + 26 * MINUTE)
    rows = await fetch(
        pool,
        "SELECT samples FROM openinfra_engine_rollups WHERE grain = $1 AND bucket_ts = $2",
        store.GRAIN_20M,
        T0,
    )
    assert rows == [{"samples": 2}]


async def test_retired_engines_are_left_out_of_every_read(pool):
    await ingest(
        pool,
        body(
            engines=[
                engine("live", name="live-model", requests=[{"ts": T0, "input_len": 5}]),
                engine("old", name="old-model", requests=[{"ts": T0, "input_len": 7}]),
            ]
        ),
        T0,
    )
    async with pool.acquire() as conn:
        await store.refresh_rollups(conn, T0 + MINUTE)
        doc = await dashboard.build_dashboard(conn, retired=("old",), now=T0 + 1_000)
        history = await store.load_history(conn, 2, retired=("old",), now=T0 + 1_000)
    assert [e["id"] for e in doc["sglang"]] == ["live"]
    assert [s["id"] for s in doc["served"]["servers"]] == ["live"]
    assert [r["server_id"] for r in doc["requests"]] == ["live"]
    assert {r["server_id"] for r in history["sglang"]} == {"live"}


async def test_request_events_list_each_engines_newest_first(pool):
    events = [{"ts": T0 - i * 1_000, "input_len": i, "output_len": 2.5} for i in range(20)]
    await ingest(pool, body(engines=[engine(requests=events)]), T0)
    await ingest(
        pool,
        body(engines=[engine(requests=[{"ts": 1_800_000_003, "e2e_s": 1.5}])]),
        T0 + 6_000,
    )
    async with pool.acquire() as conn:
        rows = await store.load_recent_requests(
            conn, [("chat-a", "chat-a"), ("missing", "missing")]
        )
    assert len(rows) == 21
    # A time below 10^12 is seconds: 1_800_000_003 s.
    assert rows[0]["ts"] == 1_800_000_003_000
    assert rows[0]["e2e_s"] == 1.5
    assert rows[1]["ts"] == T0
    assert rows[1]["output_len"] == 3  # token counts round half up
    assert rows[0]["server_id"] == "chat-a"


async def test_each_engine_keeps_only_its_newest_request_events(pool, monkeypatch):
    monkeypatch.setattr(store, "REQUESTS_KEPT", 5)
    chat = [{"ts": T0 - i * 1_000, "input_len": i} for i in range(20)]
    code = [{"ts": T0 - i * 1_000, "input_len": 100 + i} for i in range(3)]
    await ingest(
        pool,
        body(engines=[engine(requests=chat), engine("code-a", name="code", requests=code)]),
        T0,
    )
    # The next snapshot's events push the oldest of what is kept out.
    later = [{"ts": T0 + 1_000, "input_len": 99}]
    await ingest(pool, body(engines=[engine(requests=later)]), T0 + 1_000)

    rows = await fetch(
        pool,
        "SELECT engine_id, input_len FROM openinfra_request_events ORDER BY engine_id, ts DESC",
    )
    assert [(r["engine_id"], r["input_len"]) for r in rows] == [
        ("chat-a", 99),
        ("chat-a", 0),
        ("chat-a", 1),
        ("chat-a", 2),
        ("chat-a", 3),
        # The engine with fewer keeps them all.
        ("code-a", 100),
        ("code-a", 101),
        ("code-a", 102),
    ]


async def test_the_scheduled_trim_works_through_a_backlog(pool, monkeypatch):
    monkeypatch.setattr(store, "REQUESTS_KEPT", 3)
    monkeypatch.setattr(store, "TRIM_BATCH", 4)
    async with pool.acquire() as conn:
        # Written before the cap, as a release without it did.
        await conn.executemany(
            "INSERT INTO openinfra_request_events (engine_id, ts, input_len) VALUES ($1, $2, $3)",
            [("chat-a", T0 + i, i) for i in range(12)] + [("code-a", T0 + i, i) for i in range(2)],
        )
        assert await store.trim_request_events(conn) == 9
        assert await store.trim_request_events(conn) == 0
    rows = await fetch(
        pool, "SELECT engine_id, input_len FROM openinfra_request_events ORDER BY engine_id, ts"
    )
    assert [(r["engine_id"], r["input_len"]) for r in rows] == [
        ("chat-a", 9),
        ("chat-a", 10),
        ("chat-a", 11),
        ("code-a", 0),
        ("code-a", 1),
    ]


async def test_an_engines_requests_are_every_one_kept(pool):
    events = [{"ts": T0 - i * 1_000, "input_len": i} for i in range(20)]
    await ingest(pool, body(engines=[engine(requests=events)]), T0)
    await ingest(pool, body(engines=[engine(requests=events[:1])]), T0 + 1_000)
    async with pool.acquire() as conn:
        doc = await dashboard.build_requests(conn, "chat-a", now=T0)
        assert await dashboard.build_requests(conn, "missing", now=T0) is None
        assert await dashboard.build_requests(conn, "chat-a", retired=("chat-a",)) is None
    assert doc is not None
    assert doc["engine"] == "chat-a"
    assert doc["kept"] == store.REQUESTS_KEPT
    # Past the dashboard's own list, newest first, each event once.
    assert len(doc["requests"]) == 20
    assert [r["input_len"] for r in doc["requests"][:3]] == [0, 1, 2]


async def test_request_shapes_summarize_each_engines_last_hour(pool):
    # Ten events with inputs 100..1000, a fifth of each read from cache, and
    # outputs 10..100; an eleventh gives only its input.
    events = [
        {"ts": T0 - i * 1_000, "input_len": 100 * i, "cache_len": 20 * i, "output_len": 10 * i}
        for i in range(1, 11)
    ]
    await ingest(
        pool, body(engines=[engine(requests=[*events, {"ts": T0, "input_len": 1_100}])]), T0
    )
    # A second engine, and one that logged nothing.
    await ingest(
        pool,
        body(
            node="node-b",
            engines=[
                engine("chat-b", node="node-b", requests=[{"ts": T0 + 1_000, "output_len": 7}]),
                engine("quiet", node="node-b"),
            ],
        ),
        T0 + 1_000,
    )
    engines = [("quiet", "quiet"), ("chat-b", "chat-b"), ("chat-a", "chat-a")]
    async with pool.acquire() as conn:
        shapes = await store.load_request_shapes(conn, engines, T0 - store.REQUEST_SHAPE_MS)
        # Past the window's start, only the newest events are left.
        late = await store.load_request_shapes(conn, engines, T0 - 2_500)
        nothing = await store.load_request_shapes(conn, [], 0)

    # In the order asked for, without the engine that logged nothing.
    assert [s["server_id"] for s in shapes] == ["chat-b", "chat-a"]
    chat_b, chat_a = shapes
    assert chat_a["requests"] == 11
    # percentile_cont interpolates at (n - 1) * q: over 100..1100 that is 200,
    # 600 and 1000; over 20..200, 38, 110 and 182.
    assert chat_a["input_len"] == {
        "count": 11,
        "mean": 600.0,
        "p10": 200.0,
        "p50": 600.0,
        "p90": 1000.0,
    }
    assert chat_a["cache_len"] == {
        "count": 10,
        "mean": 110.0,
        "p10": 38.0,
        "p50": 110.0,
        "p90": 182.0,
    }
    assert chat_a["output_len"] == {
        "count": 10,
        "mean": 55.0,
        "p10": 19.0,
        "p50": 55.0,
        "p90": 91.0,
    }
    # A count no event gave has no summary, not a zero.
    assert chat_b["requests"] == 1
    assert chat_b["input_len"] == {"count": 0, "mean": None, "p10": None, "p50": None, "p90": None}
    assert chat_b["output_len"]["p50"] == 7.0

    # T0 - 2000, T0 - 1000 and the input-only event at T0.
    assert [(s["server_id"], s["requests"]) for s in late] == [("chat-b", 1), ("chat-a", 3)]
    assert late[1]["input_len"]["p50"] == 200.0
    assert nothing == []


async def test_the_dashboard_document_carries_the_request_shape(pool):
    old = {"ts": T0 - 10 * MINUTE, "input_len": 9_000, "output_len": 900}
    await ingest(pool, body(engines=[engine(requests=[old])]), T0)
    fresh = {"ts": T0 + 61 * MINUTE, "input_len": 400, "cache_len": 100, "output_len": 40}
    await ingest(pool, body(engines=[engine(requests=[fresh])]), T0 + 61 * MINUTE)
    async with pool.acquire() as conn:
        doc = await dashboard.build_dashboard(conn, now=T0 + 62 * MINUTE)
    # Both are listed as recent requests; only the one in the last hour is in the shape.
    assert len(doc["requests"]) == 2
    assert doc["request_shape"]["window_ms"] == 3_600_000
    (shape,) = doc["request_shape"]["servers"]
    assert shape["server_id"] == "chat-a"
    assert shape["requests"] == 1
    assert shape["input_len"]["p50"] == 400.0
    assert shape["cache_len"]["mean"] == 100.0
    json.dumps(doc)


async def test_the_dashboard_document(pool):
    await ingest(
        pool,
        body(
            node="node-b",
            cluster="lab",
            cpu={"cpu_util_pct": 20, "mem_used_mb": 1024, "mem_total_mb": 4096},
            gpus=[
                {
                    "index": 0,
                    "utilization_pct": 90,
                    "memory_used_mb": 10,
                    "memory_total_mb": 40,
                    "power_w": 300,
                    "nvlink_tx_bps": 1e9,
                    "nvlink_rx_bps": 1e9,
                },
                {"index": 1, "utilization_pct": 80, "memory_total_mb": 40},
            ],
            engines=[
                engine("b-zeta", name="zeta", node="node-b", num_queue_reqs=250),
                engine("b-alpha", name="alpha", node="node-b", num_queue_reqs=1),
                engine("b-mid", name="mid", node="node-b"),
            ],
        ),
        T0,
    )
    async with pool.acquire() as conn:
        doc = await dashboard.build_dashboard(conn, order=("mid",), now=T0 + 1_000)
    assert doc["generated_at"] == T0 + 1_000
    assert doc["fleet"] == "busy"  # 251 queued
    assert [e["name"] for e in doc["sglang"]] == ["mid", "alpha", "zeta"]
    kpis = doc["kpis"]
    assert kpis["gpus"] == 2
    assert kpis["avg_utilization_pct"] == 85.0
    assert kpis["queue_reqs"] == 251.0
    assert kpis["memory_total_mb"] == 80.0
    assert kpis["nvlink_gbps"] == 2.0
    assert kpis["ram_total_mb"] == 4096.0
    assert doc["nodes"][0]["gpu_count"] == 2
    assert "metadata" not in doc["nodes"][0]
    assert "created_at" not in doc["nodes"][0]
    assert doc["gpus"][0]["hostname"] == "node-b"
    assert doc["gpus"][0]["cluster"] == "lab"
    assert "processes" not in doc["gpus"][0]
    assert doc["sglang"][0]["hostname"] == "node-b"
    assert "created_at" not in doc["sglang"][0]
    json.dumps(doc)  # every value is plain JSON


async def test_what_the_dashboard_leaves_out_is_kept(pool):
    chat = engine()
    chat["server"]["endpoint"] = "http://10.0.0.5:30000"
    gpu = {"index": 0, "uuid": "GPU-1", "processes": [{"pid": 7}], "utilization_pct": 5}
    await ingest(pool, body(metadata={"ip": "10.0.0.5"}, gpus=[gpu], engines=[chat]), T0)
    async with pool.acquire() as conn:
        doc = await dashboard.build_dashboard(conn, now=T0 + 1_000)
    assert "metadata" not in doc["nodes"][0]
    assert not {"uuid", "processes"} & set(doc["gpus"][0])
    assert "endpoint" not in doc["sglang"][0]
    # The rows keep them, for an administrator reading the database.
    assert await fetch(pool, "SELECT metadata->>'ip' AS ip FROM openinfra_nodes") == [
        {"ip": "10.0.0.5"}
    ]
    assert await fetch(pool, "SELECT uuid, processes->0->>'pid' AS pid FROM openinfra_gpus") == [
        {"uuid": "GPU-1", "pid": "7"}
    ]
    assert await fetch(pool, "SELECT endpoint FROM openinfra_engines") == [
        {"endpoint": "http://10.0.0.5:30000"}
    ]


async def test_the_export_document(pool):
    await ingest(pool, body(engines=[engine()]), T0)
    async with pool.acquire() as conn:
        await store.refresh_rollups(conn, T0 + MINUTE)
        export = await dashboard.build_export(conn, 7.4, now=T0 + MINUTE)
    assert export["days"] == 7
    assert export["hours"] == 168
    assert export["grain_ms"] == store.GRAIN_1H
    assert export["servers"][0]["id"] == "chat-a"
    assert export["history"]["sglang"][0]["server_id"] == "chat-a"
    json.dumps(export)


async def test_the_export_follows_the_chosen_grain(pool):
    for i in range(3):
        await ingest(pool, body(engines=[engine()]), T0 + i * MINUTE)
    async with pool.acquire() as conn:
        await store.refresh_rollups(conn, T0 + 3 * MINUTE)
        export = await dashboard.build_export(conn, 1, grain=store.GRAIN_1M, now=T0 + 3 * MINUTE)
    assert export["grain_ms"] == store.GRAIN_1M
    assert export["history"]["grain_ms"] == store.GRAIN_1M
    assert [row["ts"] for row in export["history"]["sglang"]] == [
        T0,
        T0 + MINUTE,
        T0 + 2 * MINUTE,
    ]


async def test_the_day_counts_only_the_time_a_reporter_was_reporting(pool):
    # One engine starts halfway through a bucket, another stops after five
    # minutes of it; each sends 6 requests a minute every 6 s.
    for i in range(100):
        await ingest(
            pool, body(engines=[engine("late", req_per_min=6)]), T0 + 10 * MINUTE + i * 6_000
        )
    for i in range(50):
        await ingest(pool, body(engines=[engine("early", req_per_min=6)]), T0 + i * 6_000)
    now = T0 + 45 * MINUTE
    async with pool.acquire() as conn:
        await store.refresh_rollups(conn, T0 + 21 * MINUTE)
        served = await store.load_served(conn, now=now)
    day = {row["id"]: row["day"]["reqs"] for row in served["servers"]}
    # Ten minutes and five minutes of 6 requests a minute, not two whole buckets.
    assert day == {"late": 60.0, "early": 30.0}
    spans = await fetch(
        pool,
        "SELECT engine_id, first_ts, last_ts FROM openinfra_engine_rollups "
        "WHERE grain = $1 ORDER BY engine_id",
        store.GRAIN_20M,
    )
    assert spans == [
        {"engine_id": "early", "first_ts": T0, "last_ts": T0 + 49 * 6_000},
        {
            "engine_id": "late",
            "first_ts": T0 + 10 * MINUTE,
            "last_ts": T0 + 10 * MINUTE + 99 * 6_000,
        },
    ]


async def test_a_server_with_two_models_lists_its_requests_under_each(pool):
    text = 'sglang:num_running_reqs{model_name="m-one"} 1\nsglang:num_running_reqs{model_name="m-two"} 2\n'
    payload = {
        "node": {"id": "node-a"},
        "sglang": {
            "server": {"id": "multi", "node_id": "node-a"},
            "prometheus": text,
            "requests": [{"ts": T0, "input_len": 10, "e2e_s": 1.0}],
        },
    }
    await ingest(pool, payload, T0)
    async with pool.acquire() as conn:
        doc = await dashboard.build_dashboard(conn, now=T0 + 1_000)
    assert [e["id"] for e in doc["sglang"]] == ["multi:m-one", "multi:m-two"]
    assert sorted(r["server_id"] for r in doc["requests"]) == ["multi:m-one", "multi:m-two"]
    assert {r["input_len"] for r in doc["requests"]} == {10}


async def test_text_and_metrics_for_one_model_make_one_engine(pool):
    payload = {
        "node": {"id": "node-a"},
        "sglang": {
            "server": {"id": "chat-a", "node_id": "node-a", "model_name": "org/chat"},
            "prometheus": 'sglang:num_running_reqs{model_name="org/chat"} 1\n'
            'sglang:num_queue_reqs{model_name="org/chat"} 4\n',
            "metrics": {"model_name": "org/chat", "num_running_reqs": 7},
        },
    }
    await ingest(pool, payload, T0)
    rows = await fetch(
        pool, "SELECT id, server_id, num_running_reqs, num_queue_reqs FROM openinfra_engines"
    )
    # One row, the parsed metrics winning and the text filling in the rest.
    assert rows == [
        {"id": "chat-a", "server_id": "chat-a", "num_running_reqs": 7.0, "num_queue_reqs": 4.0}
    ]
    assert len(await fetch(pool, "SELECT 1 FROM openinfra_engine_samples")) == 1


async def test_a_request_event_sent_twice_is_stored_once(pool):
    events = [
        {"ts": T0, "input_len": 10, "output_len": 5, "e2e_s": 1.5},
        {"ts": T0, "input_len": 10},  # NULL fields still identify it
        {"ts": T0, "input_len": 11, "output_len": 5, "e2e_s": 1.5},  # a different request
    ]
    await ingest(pool, body(engines=[engine(requests=events)]), T0)
    # The reporter resends the same window after a lost answer.
    await ingest(pool, body(engines=[engine(requests=events)]), T0 + 6_000)
    rows = await fetch(pool, "SELECT input_len, output_len FROM openinfra_request_events")
    assert sorted((r["input_len"], r["output_len"] or 0) for r in rows) == [
        (10, 0),
        (10, 5),
        (11, 5),
    ]


async def test_samples_the_release_before_wrote_get_their_seconds(pool):
    """A rollback writes 6-second buckets; the next run converts them."""
    await ingest(pool, body(), T0)  # the live rows the keys come from
    async with pool.acquire() as conn:
        for ts, util in ((T0 + 6_300, 1), (T0 + 12_000, 2)):
            await conn.execute(
                "INSERT INTO openinfra_gpu_samples (gpu_id, bucket, ts, utilization_pct) "
                "VALUES ('node-a:0', $1, $2, $3)",
                ts // 6_000,
                ts,
                util,
            )
        # One whose second already has a per-second sample.
        await conn.execute(
            "INSERT INTO openinfra_cpu_samples (node_id, bucket, ts) VALUES ('node-a', $1, $2)",
            (T0 + 400) // 6_000,
            T0 + 400,
        )
        assert await store.convert_six_second_buckets(conn) == 3
        assert await store.convert_six_second_buckets(conn) == 0
    gpu = await fetch(pool, "SELECT bucket, ts FROM openinfra_gpu_samples ORDER BY ts")
    assert gpu == [
        {"bucket": T0 // 1_000, "ts": T0},
        {"bucket": T0 // 1_000 + 6, "ts": T0 + 6_300},
        {"bucket": T0 // 1_000 + 12, "ts": T0 + 12_000},
    ]
    cpu = await fetch(pool, "SELECT bucket, ts FROM openinfra_cpu_samples")
    assert cpu == [{"bucket": T0 // 1_000, "ts": T0}]
