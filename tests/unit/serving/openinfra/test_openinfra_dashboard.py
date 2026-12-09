"""OpenInfra's pure helpers: tab order, fleet state, windows, settings, and the field lists."""

from __future__ import annotations

import importlib
import json

import pytest

from serving.openinfra import config, dashboard, fields, store


def _engine(engine_id: str, name: str | None = None) -> dict:
    return {"id": engine_id, "name": name}


def test_engines_follow_the_configured_order_then_the_busiest():
    engines = [
        _engine("e1", "Zeta"),
        _engine("e2", "alpha"),
        _engine("e3", "embed"),
        _engine("e4", None),
        _engine("e5", "beta"),
    ]
    ordered = dashboard.order_engines(engines, ("embed", "e4", "missing"))
    assert [e["id"] for e in ordered] == ["e3", "e4", "e2", "e5", "e1"]
    # Without traffic the rest keep a stable order by name; unnamed engines
    # sort by id: "e4" before "embed".
    assert [e["id"] for e in dashboard.order_engines(engines)] == ["e2", "e5", "e4", "e3", "e1"]
    # With traffic the busiest come first, and the configured ones stay ahead.
    tokens = {"e1": 50.0, "e5": 900.0, "e3": 10_000.0}
    busiest = dashboard.order_engines(engines, (), tokens)
    assert [e["id"] for e in busiest] == ["e3", "e5", "e1", "e2", "e4"]
    pinned = dashboard.order_engines(engines, ("e4",), tokens)
    assert [e["id"] for e in pinned] == ["e4", "e3", "e5", "e1", "e2"]


def test_a_tab_is_as_busy_as_every_engine_under_its_name():
    engines = [_engine("a1", "chat"), _engine("b1", "embed"), _engine("a2", "chat")]
    # chat's two replicas served 600 between them, more than embed's 500.
    tokens = {"a1": 300.0, "a2": 300.0, "b1": 500.0}
    assert [e["id"] for e in dashboard.order_engines(engines, (), tokens)] == ["a1", "a2", "b1"]


def test_served_tokens_add_cached_computed_and_generated_tokens():
    zero = {"reqs": 0, "cache_tokens": 0, "prefill_tokens": 0, "decode_tokens": 0}
    served = {
        "servers": [
            {
                "id": "e1",
                "hour": zero,
                "day": {"reqs": 9.5, "cache_tokens": 100, "prefill_tokens": 20, "decode_tokens": 3},
            },
            {"id": "e2", "hour": {**zero, "decode_tokens": 7}, "day": zero},
        ]
    }
    assert dashboard.served_tokens(served) == {"e1": 123.0, "e2": 0.0}
    assert dashboard.served_tokens(served, "hour") == {"e1": 0.0, "e2": 7.0}
    assert dashboard.served_tokens({}) == {}


@pytest.mark.parametrize(
    ("statuses", "queued", "util", "state"),
    [
        ([], 0, None, "offline"),
        (["offline", "offline"], 0, None, "offline"),
        (["online", "degraded"], 0, 10, "degraded"),
        (["online"], 1501, 10, "degraded"),
        (["online"], 201, 10, "busy"),
        (["online"], 0, 81, "busy"),
        (["online", "offline"], 200, 80, "healthy"),
    ],
)
def test_fleet_state(statuses, queued, util, state):
    gpus = [{"status": status} for status in statuses]
    assert dashboard.fleet_state(gpus, queued, util) == state


@pytest.mark.parametrize(
    ("hours", "clamped"),
    [(0, 0.25), (1, 1), (500, 168), (float("nan"), 2.0), (float("-inf"), 2.0)],
)
def test_clamp_hours(hours, clamped):
    assert dashboard.clamp_hours(hours) == clamped


@pytest.mark.parametrize(
    ("hours", "grain"),
    [
        (0.25, 5_000),
        (0.5, 10_000),
        (1, 20_000),
        (2, store.GRAIN_1M),
        (3, store.GRAIN_1M),
        (3.25, store.GRAIN_20M),
        (24, store.GRAIN_20M),
        (25, store.GRAIN_1H),
        (168, store.GRAIN_1H),
    ],
)
def test_history_grain(hours, grain):
    assert store.history_grain(hours) == grain


def test_rollup_floor_is_a_bucket_start_the_backfill_away():
    now = 1_800_000_000_000 + 7 * 60_000
    assert store.rollup_floor(store.GRAIN_20M, now) == 1_800_000_000_000 - 36 * 3_600_000
    assert store.rollup_floor(store.GRAIN_1H, now) == 1_800_000_000_000 - 30 * 24 * 3_600_000


def test_settings(monkeypatch):
    values = {
        config.INGEST_TOKEN: "  secret  ",
        config.ENGINE_ORDER: " b,a, ,b ",
        config.RETIRED_ENGINES: "",
    }
    monkeypatch.setattr(config, "config_value", lambda key, default=None: values.get(key, default))
    assert config.ingest_token() == "secret"
    assert config.engine_order() == ("b", "a")
    assert config.retired_engines() == ()


def test_the_field_lists_match_the_tables_the_migrations_created():
    migration = importlib.import_module("migrations.versions.0026_openinfra")
    added = importlib.import_module("migrations.versions.0037_openinfra_ttft_requests")
    occupancy = importlib.import_module("migrations.versions.0038_openinfra_sm_occupancy")
    engine_columns = (*migration._ENGINE, *added._ENGINE)
    assert fields.CPU_FIELDS == migration._CPU
    assert engine_columns == fields.ENGINE_METRICS
    assert (*migration._GPU_SAMPLE, *occupancy._GPU) == fields.GPU_SAMPLE_FIELDS
    assert (*migration._GPU_ROLLUP, *occupancy._GPU) == fields.GPU_ROLLUP_FIELDS
    assert fields.CPU_HISTORY == migration._CPU_ROLLUP
    rollup = {name for name, _ in fields.ENGINE_HISTORY} | set(fields.ENGINE_SUMS)
    assert rollup == set(migration._ENGINE_ROLLUP)
    assert len(rollup) == len(migration._ENGINE_ROLLUP)
    assert {source for _, source in fields.ENGINE_HISTORY} <= set(fields.ENGINE_METRICS)
    assert set(fields.GPU_SAMPLE_FIELDS) <= set(fields.GPU_NUMBERS)


#: Live rows as :func:`store.load_snapshot` returns them, every column of the
#: tables, plus what a reporter sends that the page never shows.
_NOW = 1_800_000_000_000
_NODE_ROW = {
    "id": "gpu-host-1",
    "hostname": "gpu-host-1",
    "region": "lab",
    "cluster": "main",
    "status": "online",
    "last_seen_at": _NOW,
    "created_at": _NOW - 86_400_000,
    "metadata": '{"interval_s": 1.0, "ip": "10.0.0.5"}',
    **dict.fromkeys(fields.CPU_FIELDS, 1.0),
}
_GPU_ROW = {
    "id": "gpu-host-1:0",
    "node_id": "gpu-host-1",
    "gpu_index": 0,
    "uuid": "GPU-4c1e6a2b-9d7f-3e11-8a5c-0f2b7d9e6a31",
    "name": "Test GPU",
    "driver": "550.54.15",
    "pstate": "P0",
    "processes": '[{"pid": 4242, "name": "python3 serve.py"}]',
    "status": "online",
    "last_seen_at": _NOW,
    **dict.fromkeys(fields.GPU_NUMBERS, 1.0),
}
_ENGINE_ROW = {
    "id": "gpu-host-1-chat",
    "node_id": "gpu-host-1",
    "name": "chat",
    "model_name": "org/chat",
    "endpoint": "http://10.0.0.5:30000",
    "engine": "sglang",
    "server_id": "gpu-host-1-chat",
    "status": "online",
    "gpu_indexes": "0",
    "last_seen_at": _NOW,
    "created_at": _NOW,
    **dict.fromkeys(fields.ENGINE_METRICS, 1.0),
}


@pytest.fixture
def live_rows(monkeypatch):
    """The rows :func:`dashboard.build_dashboard` reads, with no database behind them."""
    rows = {"node": dict(_NODE_ROW), "gpu": dict(_GPU_ROW), "engine": dict(_ENGINE_ROW)}

    async def snapshot(conn, *, retired=(), now):
        return [dict(rows["node"])], [dict(rows["gpu"])], [dict(rows["engine"])]

    async def served(conn, *, retired=(), now):
        return {"hour": {}, "day": {}, "servers": []}

    async def nothing(*args, **kwargs):
        return []

    monkeypatch.setattr(store, "load_snapshot", snapshot)
    monkeypatch.setattr(store, "load_served", served)
    monkeypatch.setattr(store, "load_recent_requests", nothing)
    monkeypatch.setattr(store, "load_request_shapes", nothing)
    return rows


async def test_the_dashboard_lists_only_the_fields_the_page_reads(live_rows):
    doc = await dashboard.build_dashboard(None, now=_NOW)
    (node,), (gpu,), (engine,) = doc["nodes"], doc["gpus"], doc["sglang"]
    # Anonymous readers never see a reporter's metadata, a GPU's serial
    # number or the processes on it, or the address an engine is scraped at.
    assert set(node) == {
        "id",
        "hostname",
        "region",
        "cluster",
        "status",
        "last_seen_at",
        *fields.CPU_FIELDS,
        "gpu_count",
        "avg_utilization_pct",
    }
    assert not {"uuid", "processes"} & set(gpu)
    assert {"driver", "pstate", "hostname", "cluster", *fields.GPU_NUMBERS} <= set(gpu)
    assert not {"endpoint", "created_at"} & set(engine)
    assert {"model_name", "gpu_indexes", "ttft_avg_s", "gen_throughput"} <= set(engine)
    for value in ("10.0.0.5", "GPU-4c1e6a2b", "python3"):
        assert value not in json.dumps(doc)


async def test_a_column_a_later_migration_adds_is_not_published(live_rows):
    for row in live_rows.values():
        row["reporter_ip"] = "10.0.0.5"
    doc = await dashboard.build_dashboard(None, now=_NOW)
    assert "10.0.0.5" not in json.dumps(doc)
