"""OpenInfra's pure helpers: tab order, fleet state, windows, settings, and the field lists."""

from __future__ import annotations

import hashlib
import importlib
import json

import pytest

from serving.config.settings import get_settings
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


# --- engine aliases ------------------------------------------------------------


@pytest.fixture
def alias_secret(monkeypatch):
    """An ``API_KEY_SECRET`` to key aliases with, as every database-backed gateway has."""
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-alias-secret")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize(
    "value",
    [
        "http://10.0.0.5:30000",
        "https://user:hunter2@gpu-host.example:8443/v1",
        "http://gpu-host:30000/metrics:org/chat",
        "gpu-host-1:10.0.0.5:30000",
        "gpu-host-1:sglang.internal:0",
        "gpu-host-1:gpu-host:30000",
        "[::1]:30000",
        "fd00::5",
        "10.0.0.5",
        "user@gpu-host",
        "gpu-host:8000",
    ],
)
def test_an_engine_named_by_its_address_looks_like_one(value):
    assert dashboard.looks_like_address(value)


@pytest.mark.parametrize(
    "value",
    [
        "chat",
        "gpu-host-1-chat",
        "glm-4.6",
        "qwen2.5:7b",
        "deepseek-r1:671b",
        "llama3:latest",
        "phi3:3.8b",
        "Qwen/Qwen3-8B",
        "org/chat",
        "sglang-0",
        "engine-0123456789ab",
    ],
)
def test_an_engine_or_model_name_does_not_look_like_an_address(value):
    assert not dashboard.looks_like_address(value)


def test_an_alias_is_keyed_and_the_same_in_every_process(monkeypatch, alias_secret):
    address = "http://10.0.0.5:30000"
    alias = dashboard.engine_alias(address)
    assert alias.startswith(dashboard.ALIAS_PREFIX)
    assert len(alias) == len(dashboard.ALIAS_PREFIX) + 12
    assert int(alias.removeprefix(dashboard.ALIAS_PREFIX), 16) >= 0
    # Another process, or the same one after a restart, reads the same secret.
    get_settings.cache_clear()
    assert dashboard.engine_alias(address) == alias
    assert dashboard.engine_alias("http://10.0.0.6:30000") != alias
    # Keyed: nothing derived from the address alone gives it.
    assert (
        alias.removeprefix(dashboard.ALIAS_PREFIX)
        not in hashlib.sha256(address.encode()).hexdigest()
    )
    monkeypatch.setenv("API_KEY_SECRET", "another-deployments-secret")
    get_settings.cache_clear()
    assert dashboard.engine_alias(address) != alias


def test_no_alias_is_made_without_a_secret(monkeypatch):
    monkeypatch.setenv("API_KEY_SECRET", "   ")
    get_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match="API_KEY_SECRET"):
            dashboard.engine_alias("http://10.0.0.5:30000")
        # A fleet whose engines are all named needs no key.
        assert dashboard.public_engine_ids(["gpu-host-1-chat"]) == {
            "gpu-host-1-chat": "gpu-host-1-chat"
        }
    finally:
        get_settings.cache_clear()


def test_the_public_ids_find_an_address_only_by_its_alias(alias_secret):
    address = "gpu-host-1:10.0.0.5:30000"
    known = dashboard.public_engine_ids([address, "gpu-host-1-chat"])
    assert known == {dashboard.engine_alias(address): address, "gpu-host-1-chat": "gpu-host-1-chat"}
    assert address not in known


#: An engine the reporter named after its scrape URL: its id, its name (which
#: defaults to the id) and its events' server id are all that URL, credentials
#: and all.
_URL = "http://scraper:hunter2@10.0.0.5:30000"


async def test_an_engine_named_by_its_address_is_published_by_its_alias(
    monkeypatch, live_rows, alias_secret
):
    live_rows["engine"].update(id=_URL, name=_URL, server_id=_URL, endpoint=_URL)
    plain = {**_ENGINE_ROW, "id": "gpu-host-1-embed", "name": "embed"}
    served_row = {"reqs": 1, "cache_tokens": 1, "prefill_tokens": 1, "decode_tokens": 1}

    async def snapshot(conn, *, retired=(), now):
        return [dict(_NODE_ROW)], [dict(_GPU_ROW)], [dict(live_rows["engine"]), dict(plain)]

    async def served(conn, *, retired=(), now):
        servers = [
            {"id": _URL, "name": _URL, "hour": served_row, "day": served_row},
            {"id": "gpu-host-1-embed", "name": "embed", "hour": served_row, "day": served_row},
        ]
        return {"hour": served_row, "day": served_row, "servers": servers}

    async def requests(conn, engines, limit=None):
        return [{"server_id": row_id, "ts": _NOW, "model": _URL} for row_id, _ in engines]

    async def shapes(conn, engines, since):
        return [{"server_id": row_id, "requests": 1} for row_id, _ in engines]

    monkeypatch.setattr(store, "load_snapshot", snapshot)
    monkeypatch.setattr(store, "load_served", served)
    monkeypatch.setattr(store, "load_recent_requests", requests)
    monkeypatch.setattr(store, "load_request_shapes", shapes)

    doc = await dashboard.build_dashboard(None, now=_NOW)
    text = json.dumps(doc)
    for leaked in ("10.0.0.5", "hunter2", "scraper", "30000", "://"):
        assert leaked not in text
    alias = dashboard.engine_alias(_URL)
    # The page matches an engine across these by its id, so each has the alias.
    named = {(alias, alias), ("gpu-host-1-embed", "embed")}
    assert {(e["id"], e["name"]) for e in doc["sglang"]} == named
    assert {(s["id"], s["name"]) for s in doc["served"]["servers"]} == named
    assert {r["server_id"] for r in doc["requests"]} == {alias, "gpu-host-1-embed"}
    assert {s["server_id"] for s in doc["request_shape"]["servers"]} == {alias, "gpu-host-1-embed"}
    assert {r["model"] for r in doc["requests"]} == {alias}
    assert {e["model_name"] for e in doc["sglang"]} == {"org/chat"}


async def test_an_engine_named_after_its_url_flag_keeps_its_own_name(live_rows, alias_secret):
    # ``--sglang-url`` names an engine ``<node_id>:<host>:<port>``, and its tab
    # ``sglang-<i>``: only the id is an address.
    address = "gpu-host-1:10.0.0.5:30000"
    live_rows["engine"].update(id=address, name="sglang-0", server_id=address)
    doc = await dashboard.build_dashboard(None, now=_NOW)
    (engine,) = doc["sglang"]
    assert (engine["id"], engine["name"]) == (dashboard.engine_alias(address), "sglang-0")
    assert "10.0.0.5" not in json.dumps(doc)


async def test_an_engines_history_and_requests_name_it_by_its_alias(monkeypatch, alias_secret):
    alias = dashboard.engine_alias(_URL)

    async def history(conn, hours, *, grain=None, node="", retired=(), now):
        point = {"node_id": "gpu-host-1", "server_id": _URL, "name": _URL, "ts": now}
        named = {"node_id": "gpu-host-1", "server_id": "e2", "name": "embed", "ts": now}
        return {"grain_ms": 60_000, "gpu": [], "sglang": [point, dict(point), named], "cpu": []}

    monkeypatch.setattr(store, "load_history", history)
    doc = await dashboard.build_history(None, 2, now=_NOW)
    assert [(p["server_id"], p["name"]) for p in doc["sglang"]] == [
        (alias, alias),
        (alias, alias),
        ("e2", "embed"),
    ]
    assert "10.0.0.5" not in json.dumps(doc)

    class Conn:
        async def fetchrow(self, sql, engine_id):
            return {"id": engine_id, "server_id": None} if engine_id == _URL else None

    async def requests(conn, engines, limit=None):
        assert engines == [(_URL, _URL)]
        return [{"server_id": _URL, "ts": _NOW, "model": "org/chat"}]

    monkeypatch.setattr(store, "load_recent_requests", requests)
    kept = await dashboard.build_requests(Conn(), _URL, now=_NOW)
    assert kept["engine"] == alias
    assert kept["requests"] == [{"server_id": alias, "ts": _NOW, "model": "org/chat"}]
    assert await dashboard.build_requests(Conn(), alias, now=_NOW) is None
