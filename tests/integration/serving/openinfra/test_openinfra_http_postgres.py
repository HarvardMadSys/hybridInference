"""OpenInfra end to end over HTTP: a reporter's snapshot in, the page's documents out."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.config.distribution import get_distribution_config
from serving.config.settings import get_settings
from serving.openinfra import config, dashboard
from serving.servers.deps import get_db_logger
from serving.servers.routers import openinfra
from tests.fixtures import postgres
from tests.fixtures.application_documents import seed_site
from tests.fixtures.openinfra_store import TABLES

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

TOKEN = "test-ingest-token-0123456789abcdef"
MANIFEST = """\
schema_version: 1
distribution:
  id: example-site
  display_name: Example Site
  release: 2026.11.1
features:
  routers: [fixed]
  openinfra: true
"""


@pytest_asyncio.fixture
async def client(monkeypatch, tmp_path):
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(MANIFEST)
    seed_site(monkeypatch, manifest)
    monkeypatch.setattr(
        config,
        "config_value",
        lambda key, default=None: {config.INGEST_TOKEN: TOKEN}.get(key, default),
    )
    get_settings.cache_clear()
    get_distribution_config.cache_clear()
    openinfra.clear_caches()
    pool = await postgres.create_pool(min_size=1, max_size=2)
    async with pool.acquire() as conn:
        await conn.execute(f"TRUNCATE {', '.join(TABLES)}")
    app = FastAPI()
    app.include_router(openinfra.router)
    app.dependency_overrides[get_db_logger] = lambda: SimpleNamespace(pool=pool)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            yield http
    finally:
        async with pool.acquire() as conn:
            await conn.execute(f"TRUNCATE {', '.join(TABLES)}")
        await pool.close()
        get_settings.cache_clear()
        get_distribution_config.cache_clear()


async def test_a_reported_snapshot_is_on_the_page(client):
    taken = int(time.time() * 1000)
    snapshot = {
        "ts": taken,
        "node": {
            "id": "node-a",
            "hostname": "node-a",
            "region": "lab",
            "cpu": {"cpu_util_pct": 12.5, "mem_used_mb": 2048, "mem_total_mb": 8192},
        },
        "gpus": [
            {
                "index": 0,
                "name": "Test GPU",
                "utilization_pct": 77,
                "memory_used_mb": 30,
                "memory_total_mb": 80,
                "temperature_c": 60,
                "power_w": 400,
            },
        ],
        "sglang": [
            {
                "server": {
                    "id": "node-a-chat",
                    "node_id": "node-a",
                    "name": "chat-model",
                    "engine": "vllm",
                    "gpu_indexes": "0",
                },
                "metrics": {
                    "num_running_reqs": 4,
                    "num_queue_reqs": 2,
                    "gen_throughput": 512,
                    "req_per_min": 30,
                    "prefill_tps": 100,
                },
                "requests": [
                    {"ts": taken - 5_000, "input_len": 900, "output_len": 120, "ttft_s": 0.4}
                ],
            }
        ],
    }
    stored = await client.post(
        "/internal/openinfra/ingest", json=snapshot, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert stored.status_code == 200
    assert stored.json() == {"ok": True, "gpus": 1, "sglang": 1}

    page = await client.get("/public-openinfra")
    assert page.status_code == 200
    doc = page.json()
    assert doc["fleet"] == "healthy"
    assert doc["kpis"]["gpus_online"] == 1
    assert doc["kpis"]["running_reqs"] == 4
    assert [(e["id"], e["engine"], e["hostname"]) for e in doc["sglang"]] == [
        ("node-a-chat", "vllm", "node-a")
    ]
    assert doc["gpus"][0]["name"] == "Test GPU"
    assert doc["requests"][0]["input_len"] == 900
    assert doc["served"]["servers"][0]["id"] == "node-a-chat"
    assert doc["served"]["hour"]["reqs"] == 0.5  # 30/min over one second

    history = await client.get("/public-openinfra/history?hours=2")
    assert history.status_code == 200
    rows = history.json()
    assert rows["grain_ms"] == 60_000
    assert [r["utilization_pct"] for r in rows["gpu"]] == [77.0]
    assert [r["running"] for r in rows["sglang"]] == [4.0]
    assert [r["cpu_util_pct"] for r in rows["cpu"]] == [12.5]


async def test_the_page_leaves_out_what_a_reporter_says_about_itself(client):
    """A host's metadata, a GPU's serial number and processes, an engine's address."""
    taken = int(time.time() * 1000)
    snapshot = {
        "ts": taken,
        "node": {
            "id": "node-a",
            "hostname": "node-a",
            "metadata": {"interval_s": 1.0, "ip": "10.0.0.5"},
            "cpu": {"cpu_util_pct": 12.5},
        },
        "gpus": [
            {
                "index": 0,
                "name": "Test GPU",
                "uuid": "GPU-4c1e6a2b-9d7f-3e11-8a5c-0f2b7d9e6a31",
                "processes": [{"pid": 4242, "name": "python3 serve.py"}],
                "utilization_pct": 77,
            },
        ],
        "sglang": [
            {
                "server": {
                    "id": "node-a-chat",
                    "node_id": "node-a",
                    "name": "chat-model",
                    "endpoint": "http://10.0.0.5:30000",
                },
                "metrics": {"num_running_reqs": 4},
            }
        ],
    }
    stored = await client.post(
        "/internal/openinfra/ingest", json=snapshot, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert stored.status_code == 200

    page = await client.get("/public-openinfra")
    assert page.status_code == 200
    doc = page.json()
    assert [gpu["name"] for gpu in doc["gpus"]] == ["Test GPU"]
    assert [engine["name"] for engine in doc["sglang"]] == ["chat-model"]
    assert "metadata" not in doc["nodes"][0]
    assert not {"uuid", "processes"} & set(doc["gpus"][0])
    assert "endpoint" not in doc["sglang"][0]
    for value in ("10.0.0.5", "GPU-4c1e6a2b", "python3"):
        assert value not in page.text


async def test_dropped_request_events_are_counted_in_the_answer(client, caplog):
    taken = int(time.time() * 1000)
    snapshot = {
        "ts": taken,
        "sglang": [
            {
                "server": {"id": "e", "node_id": "node-a"},
                "metrics": {"num_running_reqs": 1},
                "requests": [{"ts": taken - 3_600_000, "input_len": 5}, {"input_len": 6}],
            }
        ],
    }
    stored = await client.post(
        "/internal/openinfra/ingest", json=snapshot, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert stored.json() == {"ok": True, "gpus": 0, "sglang": 1, "requests_dropped": 1}
    assert "dropped 1 request events" in caplog.text


async def test_an_engines_kept_requests_are_served_by_its_id(client):
    taken = int(time.time() * 1000)
    snapshot = {
        "ts": taken,
        "sglang": [
            {
                "server": {"id": "node-a-glm", "node_id": "node-a", "engine": "vllm"},
                "metrics": {"num_running_reqs": 1},
                "requests": [
                    {"ts": taken - i * 1_000, "input_len": 100 + i, "e2e_s": 1.0} for i in range(3)
                ],
            }
        ],
    }
    stored = await client.post(
        "/internal/openinfra/ingest", json=snapshot, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert stored.status_code == 200

    listed = await client.get("/public-openinfra/requests", params={"engine": "node-a-glm"})
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "public, max-age=5"
    doc = listed.json()
    assert doc["engine"] == "node-a-glm"
    assert doc["kept"] == 200
    assert [r["input_len"] for r in doc["requests"]] == [100, 101, 102]
    assert {r["server_id"] for r in doc["requests"]} == {"node-a-glm"}

    for params, code in (
        ({"engine": "no-such-engine"}, 404),
        ({"engine": "x" * 201}, 400),
        ({}, 422),
    ):
        assert (await client.get("/public-openinfra/requests", params=params)).status_code == code


async def test_an_engine_named_by_its_address_is_published_by_its_alias(client, monkeypatch):
    """An engine the reporter named after its scrape URL, or ``<node>:<host>:<port>``."""
    monkeypatch.setenv("API_KEY_SECRET", "integration-alias-secret")
    get_settings.cache_clear()
    taken = int(time.time() * 1000)
    url = "http://scraper:hunter2@10.0.0.5:30000"
    flag = "node-a:10.0.0.6:30001"
    snapshot = {
        "ts": taken,
        "node": {"id": "node-a", "hostname": "node-a"},
        "sglang": [
            {
                # A node-config entry without an id: named, and listed, as its URL.
                "server": {"id": url, "node_id": "node-a", "endpoint": url},
                "metrics": {"num_running_reqs": 1, "req_per_min": 30},
                "requests": [{"ts": taken - 1_000, "input_len": 100, "e2e_s": 1.0}],
            },
            {
                # ``--sglang-url``: the id is the host and port, the name its own.
                "server": {"id": flag, "node_id": "node-a", "name": "sglang-1"},
                "metrics": {"num_running_reqs": 2, "req_per_min": 30},
                "requests": [{"ts": taken - 2_000, "input_len": 200, "e2e_s": 1.0}],
            },
        ],
    }
    stored = await client.post(
        "/internal/openinfra/ingest", json=snapshot, headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert stored.status_code == 200
    url_alias, flag_alias = dashboard.engine_alias(url), dashboard.engine_alias(flag)

    page = await client.get("/public-openinfra")
    history = await client.get("/public-openinfra/history?hours=2")
    assert page.status_code == history.status_code == 200
    doc = page.json()
    assert {(e["id"], e["name"]) for e in doc["sglang"]} == {
        (url_alias, url_alias),
        (flag_alias, "sglang-1"),
    }
    assert {(s["id"], s["name"]) for s in doc["served"]["servers"]} == {
        (url_alias, url_alias),
        (flag_alias, "sglang-1"),
    }
    assert {r["server_id"] for r in doc["requests"]} == {url_alias, flag_alias}
    assert {s["server_id"] for s in doc["request_shape"]["servers"]} == {url_alias, flag_alias}
    assert {p["server_id"] for p in history.json()["sglang"]} == {url_alias, flag_alias}
    for body in (page.text, history.text):
        for leaked in ("10.0.0.5", "10.0.0.6", "hunter2", "scraper", "://"):
            assert leaked not in body

    # The page asks for an engine's requests by the id it lists it under.
    listed = await client.get("/public-openinfra/requests", params={"engine": url_alias})
    assert listed.status_code == 200
    assert listed.json()["engine"] == url_alias
    assert [(r["server_id"], r["input_len"]) for r in listed.json()["requests"]] == [
        (url_alias, 100)
    ]
    assert "hunter2" not in listed.text
    for address in (url, flag):
        refused = await client.get("/public-openinfra/requests", params={"engine": address})
        assert refused.status_code == 404

    # The tables keep the stored ids, so the engine's history goes on under them.
    conn = await postgres.connect()
    try:
        ids = {row["id"] for row in await conn.fetch("SELECT id FROM openinfra_engines")}
        events = {
            row["engine_id"]
            for row in await conn.fetch("SELECT engine_id FROM openinfra_request_events")
        }
    finally:
        await conn.close()
    assert ids == events == {url, flag}
