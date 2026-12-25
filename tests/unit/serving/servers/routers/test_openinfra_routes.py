"""Contract for OpenInfra's routes: the opt-in public reads, the token-gated ingest, the export."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from serving.config.distribution import get_distribution_config
from serving.config.settings import get_settings, settings
from serving.openinfra import config, dashboard
from serving.servers.deps import get_db_pool, get_operational_store, verify_admin_access
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import openinfra, site_config
from serving.servers.routers.admin import openinfra as admin_openinfra
from serving.storage import pools
from serving.utils.auth_failure_blocklist import is_ip_blocked, record_auth_failure
from tests.fixtures.application_documents import seed_site

MANIFEST = """\
schema_version: 1
distribution:
  id: example-site
  display_name: Example Site
  release: 2026.11.1
features:
  routers: [fixed]
{extra}"""

TOKEN = "test-ingest-token-0123456789abcdef"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    get_settings.cache_clear()
    get_distribution_config.cache_clear()
    openinfra.clear_caches()
    yield
    get_settings.cache_clear()
    get_distribution_config.cache_clear()
    openinfra.clear_caches()


def _publish(monkeypatch, tmp_path, extra: str = "  openinfra: true\n") -> None:
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(MANIFEST.format(extra=extra))
    seed_site(monkeypatch, manifest)
    get_settings.cache_clear()
    get_distribution_config.cache_clear()


def _settings(monkeypatch, **values: str) -> None:
    monkeypatch.setattr(config, "config_value", lambda key, default=None: values.get(key, default))


class FakeConn:
    """Records statements; transactions are no-ops."""

    def __init__(self, nodes: tuple[str, ...] = ("node-a",)) -> None:
        self.statements: list[str] = []
        self.nodes = nodes
        self.node_reads = 0

    async def fetch(self, sql, *args):
        assert sql == "SELECT id FROM openinfra_nodes"
        self.node_reads += 1
        return [{"id": node} for node in self.nodes]

    @asynccontextmanager
    async def _transaction(self):
        yield

    def transaction(self, **_kwargs):
        return self._transaction()

    async def execute(self, sql, *args):
        self.statements.append(sql)

    async def executemany(self, sql, rows):
        self.statements.append(sql)


def _db(conn: FakeConn | None = None):
    conn = conn or FakeConn()

    @asynccontextmanager
    async def acquire():
        yield conn

    db = MagicMock()
    db.acquire = acquire
    return db


def _app(db) -> FastAPI:
    app = FastAPI()
    app.include_router(openinfra.router)
    app.include_router(site_config.router)
    app.include_router(admin_openinfra.router)
    app.dependency_overrides[get_db_pool] = lambda: db
    app.dependency_overrides[get_operational_store] = lambda: None
    return app


async def _call(db, method: str, path: str, **kwargs):
    async with AsyncClient(transport=ASGITransport(app=_app(db)), base_url="http://test") as client:
        return await client.request(method, path, **kwargs)


@pytest.fixture
def builds(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake_dashboard(conn, **kwargs):
        calls.append(("dashboard", kwargs))
        return {"generated_at": 1, "fleet": "healthy", "sglang": []}

    async def fake_history(conn, hours, **kwargs):
        calls.append(("history", {"hours": hours, **kwargs}))
        return {"generated_at": 1, "grain_ms": 60_000, "gpu": [], "sglang": [], "cpu": []}

    monkeypatch.setattr(dashboard, "build_dashboard", fake_dashboard)
    monkeypatch.setattr(dashboard, "build_history", fake_history)
    return calls


# --- public reads ------------------------------------------------------------


async def test_missing_engine_is_validated_before_checking_publication():
    assert (await _call(None, "GET", "/public-openinfra/requests")).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/public-openinfra", "/public-openinfra/history"])
async def test_hidden_without_a_manifest(builds, path):
    assert (await _call(_db(), "GET", path)).status_code == 404
    assert builds == []


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ["", "  openinfra: false\n"])
async def test_hidden_unless_the_distribution_opts_in(monkeypatch, tmp_path, builds, extra):
    _publish(monkeypatch, tmp_path, extra)
    assert (await _call(_db(), "GET", "/public-openinfra")).status_code == 404


@pytest.mark.asyncio
async def test_a_burst_of_readers_costs_one_build(monkeypatch, tmp_path, builds):
    _publish(monkeypatch, tmp_path)
    db = _db()
    async with AsyncClient(transport=ASGITransport(app=_app(db)), base_url="http://test") as client:
        for _ in range(5):
            assert (await client.get("/public-openinfra")).status_code == 200
            assert (await client.get("/public-openinfra/history?hours=24")).status_code == 200
    assert [kind for kind, _ in builds] == ["dashboard", "history"]


_POINT = {"gpu_id": "gpu-é-\u2028", "ts": 1, "power_w": 0.1, "fan_speed_pct": None, "ok": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "document",
    [
        {},
        {"generated_at": 1, "grain_ms": 5_000, "gpu": [], "sglang": [], "cpu": []},
        {"generated_at": 1, "gpu": [_POINT] * 1_203, "sglang": [_POINT] * 500, "cpu": [_POINT]},
        {"days": 1, "retention": {}, "history": {"grain_ms": 1, "gpu": [_POINT] * 501, "cpu": []}},
        {'quoted "é"': "ü\n", "nested": [[], [1, 2.5e-300], {"a": [{}]}], "none": None},
    ],
)
async def test_a_document_reads_as_a_json_response(document):
    assert await openinfra.render_document(document) == JSONResponse(document).body


@pytest.mark.asyncio
async def test_a_large_history_is_rendered_in_turns_after_its_connection_is_released(
    monkeypatch, tmp_path
):
    _publish(monkeypatch, tmp_path)
    held = 0
    held_while_encoding = []
    turns = 0
    encode = openinfra._encode

    @asynccontextmanager
    async def acquire():
        nonlocal held
        held += 1
        try:
            yield FakeConn()
        finally:
            held -= 1

    def watched_encode(value):
        held_while_encoding.append(held)
        return encode(value)

    async def fake_history(conn, hours, **kwargs):
        assert held == 1
        return {"grain_ms": 5_000, "gpu": [_POINT] * 5_000, "sglang": [], "cpu": []}

    async def other_requests():
        nonlocal turns
        while True:
            if held_while_encoding:
                turns += 1
            await asyncio.sleep(0)

    monkeypatch.setattr(openinfra, "_encode", watched_encode)
    monkeypatch.setattr(dashboard, "build_history", fake_history)
    db = MagicMock()
    db.acquire = acquire
    others = asyncio.create_task(other_requests())
    try:
        body = await openinfra.history_document(db, 6.0, 5_000, "")
    finally:
        others.cancel()
    assert len(json.loads(body)["gpu"]) == 5_000
    assert set(held_while_encoding) == {0}
    # Ten slices of 500 points, and a turn for everyone else after each.
    assert turns >= 10


@pytest.mark.asyncio
async def test_histories_take_turns_and_leave_the_other_connections_free(
    monkeypatch, tmp_path, builds, caplog
):
    """One without a turn waits without a connection, then is told when to ask again."""
    _publish(monkeypatch, tmp_path)
    monkeypatch.setattr(pools, "HISTORY_READ_WAIT_SEC", 0.05)
    finish = asyncio.Event()
    held = peak = 0

    @asynccontextmanager
    async def acquire():
        nonlocal held, peak
        held += 1
        peak = max(peak, held)
        try:
            yield FakeConn()
        finally:
            held -= 1

    async def slow_history(conn, hours, **kwargs):
        await finish.wait()
        return {"grain_ms": 60_000, "gpu": [], "sglang": [], "cpu": []}

    monkeypatch.setattr(dashboard, "build_history", slow_history)
    db = MagicMock()
    db.acquire = acquire
    app = _app(db)
    install_exception_handlers(app)
    paths = [f"/public-openinfra/history?hours={hours}" for hours in (0.25, 0.5, 1, 2, 3)]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        reads = [asyncio.create_task(client.get(path)) for path in paths]
        # The first two have their turn and wait for `finish`; the others are refused.
        await asyncio.wait(reads[2:], timeout=10)
        refused = [read.result() for read in reads if read.done()]
        held_by_histories = peak
        live = await client.get("/public-openinfra")
        finish.set()
        await asyncio.gather(*reads)
        again = [await client.get(path) for path in paths]

    assert held_by_histories == pools.OPENINFRA_HISTORIES_MAX == 2
    # The live figures do not wait behind the histories.
    assert live.status_code == 200
    assert [resp.status_code for resp in refused] == [503] * 3
    assert {resp.headers["retry-after"] for resp in refused} == {"1"}
    # A full house is not a fault of the database: a line each, no traceback.
    assert not [record for record in caplog.records if record.exc_info]
    # The turns came back, and no refusal was kept.
    assert [resp.status_code for resp in again] == [200] * len(paths)


@pytest.mark.asyncio
async def test_a_history_with_a_nan_is_a_503(monkeypatch, tmp_path):
    _publish(monkeypatch, tmp_path)

    async def fake_history(conn, hours, **kwargs):
        return {"grain_ms": 60_000, "gpu": [{"power_w": float("nan")}], "sglang": [], "cpu": []}

    monkeypatch.setattr(dashboard, "build_history", fake_history)
    assert (await _call(_db(), "GET", "/public-openinfra/history")).status_code == 503


PASSWORD = "test-history-password"


@pytest.mark.asyncio
async def test_history_at_a_chosen_grain(monkeypatch, tmp_path, builds):
    _publish(monkeypatch, tmp_path)
    resp = await _call(_db(), "GET", "/public-openinfra/history?hours=0.5&grain=5")
    assert resp.status_code == 200
    # Five-second points over half an hour are anyone's, reused for their five seconds.
    assert resp.headers["cache-control"] == "public, max-age=5"
    assert builds == [("history", {"hours": 0.5, "grain": 5_000, "node": "", "retired": ()})]


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", ["0.25", "2"])
async def test_one_second_points_are_an_administrators(monkeypatch, tmp_path, builds, hours):
    _publish(monkeypatch, tmp_path)
    _settings(monkeypatch, OPENINFRA_HISTORY_PASSWORD=PASSWORD)
    resp = await _call(
        _db(),
        "GET",
        f"/public-openinfra/history?hours={hours}&grain=1",
        headers={"X-OpenInfra-Password": PASSWORD},
    )
    # Refused over any window, whether or not the password comes with it.
    assert resp.status_code == 403
    assert resp.json()["detail"]["error"]["type"] == "openinfra_admin_only"
    assert builds == []


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["0", "1.0004", "abc", "nan", "7200"])
async def test_a_grain_that_is_not_offered_is_refused(monkeypatch, tmp_path, builds, raw):
    _publish(monkeypatch, tmp_path)
    resp = await _call(_db(), "GET", f"/public-openinfra/history?grain={raw}")
    assert resp.status_code == 400
    assert builds == []


@pytest.mark.parametrize(
    ("hours", "grain", "needed"),
    [
        (2, None, False),
        (168, None, False),
        (2, 1_000, False),
        (3, 1_000, True),
        (168, 300_000, False),
    ],
)
def test_more_than_7200_points_a_series_need_the_password(hours, grain, needed):
    assert openinfra.needs_password(hours, grain) is needed


@pytest.mark.asyncio
async def test_a_fine_history_needs_the_password(monkeypatch, tmp_path, builds):
    _publish(monkeypatch, tmp_path)
    _settings(monkeypatch, OPENINFRA_HISTORY_PASSWORD=PASSWORD)
    path = "/public-openinfra/history?hours=24&grain=5"
    db = _db()
    async with AsyncClient(transport=ASGITransport(app=_app(db)), base_url="http://test") as client:
        missing = await client.get(path)
        wrong = await client.get(path, headers={"X-OpenInfra-Password": "not-it"})
        assert builds == []
        right = await client.get(path, headers={"X-OpenInfra-Password": PASSWORD})
        # What one reader was served is not handed to the next without the password.
        after = await client.get(path)
    assert missing.status_code == wrong.status_code == after.status_code == 401
    assert missing.json()["detail"]["error"]["type"] == "openinfra_password_required"
    assert right.status_code == 200
    assert right.headers["cache-control"] == "private, max-age=30"
    assert builds == [("history", {"hours": 24.0, "grain": 5_000, "node": "", "retired": ()})]


@pytest.mark.asyncio
async def test_no_fine_history_while_no_password_is_set(monkeypatch, tmp_path, builds):
    _publish(monkeypatch, tmp_path)
    _settings(monkeypatch)
    resp = await _call(
        _db(),
        "GET",
        "/public-openinfra/history?hours=12&grain=5",
        headers={"X-OpenInfra-Password": ""},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["error"]["type"] == "openinfra_fine_history_off"
    assert builds == []


@pytest.mark.asyncio
async def test_more_than_a_day_of_seconds_is_never_served(monkeypatch, tmp_path, builds):
    query = "hours=168&grain=5"
    _publish(monkeypatch, tmp_path)
    _settings(monkeypatch, OPENINFRA_HISTORY_PASSWORD=PASSWORD)
    resp = await _call(
        _db(),
        "GET",
        f"/public-openinfra/history?{query}",
        headers={"X-OpenInfra-Password": PASSWORD},
    )
    assert resp.status_code == 400
    assert builds == []


# --- an engine's requests ------------------------------------------------------

#: An engine the reporter named after its scrape URL, and one with an id of its own.
ADDRESS = "http://10.0.0.5:30000"
NAMED = "gpu-host-1-chat"


class EngineConn(FakeConn):
    """Answers the engine list the requests read checks an ``engine`` against."""

    def __init__(self, engines: tuple[str, ...] = (ADDRESS, NAMED)) -> None:
        super().__init__()
        self.engines = engines
        self.engine_reads = 0

    async def fetch(self, sql, *args):
        assert sql == "SELECT id FROM openinfra_engines"
        self.engine_reads += 1
        return [{"id": engine} for engine in self.engines]


@pytest.fixture
def request_builds(monkeypatch):
    """The stored ids :func:`dashboard.build_requests` is asked for, with an alias key set."""
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-alias-secret")
    get_settings.cache_clear()
    asked: list[str] = []

    async def fake_requests(conn, engine_id, **kwargs):
        asked.append(engine_id)
        return {"generated_at": 1, "engine": "listed", "kept": 2000, "requests": []}

    monkeypatch.setattr(dashboard, "build_requests", fake_requests)
    return asked


@pytest.mark.asyncio
async def test_an_engine_named_by_an_address_is_asked_for_by_its_alias(
    monkeypatch, tmp_path, request_builds
):
    _publish(monkeypatch, tmp_path)
    alias = dashboard.engine_alias(ADDRESS)
    conn = EngineConn()
    async with AsyncClient(
        transport=ASGITransport(app=_app(_db(conn))), base_url="http://test"
    ) as client:
        by_alias = await client.get("/public-openinfra/requests", params={"engine": alias})
        by_id = await client.get("/public-openinfra/requests", params={"engine": NAMED})
        by_address = await client.get("/public-openinfra/requests", params={"engine": ADDRESS})
        made_up = await client.get(
            "/public-openinfra/requests", params={"engine": "engine-000000000000"}
        )
    assert by_alias.status_code == by_id.status_code == 200
    # The alias is resolved here: the requests are read by the stored id.
    assert request_builds == [ADDRESS, NAMED]
    # The address itself is no id the page knows, so it confirms nothing.
    assert by_address.status_code == made_up.status_code == 404
    assert by_address.json() == made_up.json()
    assert conn.engine_reads == 1


@pytest.mark.asyncio
async def test_a_retired_engine_is_not_found_by_its_alias(monkeypatch, tmp_path, request_builds):
    _publish(monkeypatch, tmp_path)
    _settings(monkeypatch, OPENINFRA_RETIRED_ENGINES=ADDRESS)
    resp = await _call(
        _db(EngineConn()),
        "GET",
        "/public-openinfra/requests",
        params={"engine": dashboard.engine_alias(ADDRESS)},
    )
    assert resp.status_code == 404
    assert request_builds == []


# --- the password and the auth-failure blocklist -------------------------------

FINE = "/public-openinfra/history?hours=24&grain=5"
WRONG_PASSWORD = "not-the-history-password"
READER = "11.0.0.31"
THRESHOLD = 3


@pytest.fixture
def small_limits(monkeypatch):
    """A block after three failures, for resolved and unresolved sources alike."""
    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    for prefix in ("", "unresolved_"):
        monkeypatch.setattr(settings, f"{prefix}auth_failure_block_threshold", THRESHOLD)
        monkeypatch.setattr(settings, f"{prefix}auth_failure_block_window_sec", 100)
        monkeypatch.setattr(settings, f"{prefix}auth_failure_block_duration_sec", 1000)


def _reader(db) -> AsyncClient:
    """A client at :data:`READER`, the source a wrong password counts against."""
    transport = ASGITransport(app=_app(db), client=(READER, 50000))
    return AsyncClient(transport=transport, base_url="http://test")


def _password(value: str) -> dict[str, str]:
    return {openinfra.PASSWORD_HEADER: value}


@pytest.mark.asyncio
async def test_wrong_passwords_block_their_source_even_for_the_right_one(
    monkeypatch, tmp_path, builds, small_limits, caplog
):
    _publish(monkeypatch, tmp_path)
    _settings(monkeypatch, OPENINFRA_HISTORY_PASSWORD=PASSWORD)
    caplog.set_level(logging.WARNING)
    async with _reader(_db()) as client:
        for _ in range(THRESHOLD):
            wrong = await client.get(FINE, headers=_password(WRONG_PASSWORD))
            assert wrong.status_code == 401
            assert wrong.json()["detail"]["error"]["type"] == "openinfra_password_required"
        refused = await client.get(FINE, headers=_password(PASSWORD))

    assert refused.status_code == 429
    assert refused.json()["detail"]["error"]["type"] == "rate_limited"
    assert 1 <= int(refused.headers["Retry-After"]) <= 1000
    logged = [record for record in caplog.records if record.getMessage() == "shared_secret_refused"]
    assert len(logged) == THRESHOLD
    assert {record.setting for record in logged} == {config.HISTORY_PASSWORD}
    for record in logged:
        dumped = json.dumps(record.__dict__, default=str)
        assert WRONG_PASSWORD not in dumped and PASSWORD not in dumped
    assert builds == []


@pytest.mark.asyncio
async def test_a_blocked_source_is_refused_the_password_and_still_reads_the_rest(
    monkeypatch, tmp_path, builds, small_limits
):
    _publish(monkeypatch, tmp_path)
    _settings(monkeypatch, OPENINFRA_HISTORY_PASSWORD=PASSWORD)
    for _ in range(THRESHOLD):
        await record_auth_failure(READER)
    async with _reader(_db()) as client:
        right = await client.get(FINE, headers=_password(PASSWORD))
        coarse = await client.get("/public-openinfra/history?hours=24")
        free_grain = await client.get(
            "/public-openinfra/history?hours=0.5&grain=5", headers=_password(WRONG_PASSWORD)
        )

    # Refused before the compare, so even a right guess tells it nothing.
    assert right.status_code == 429
    assert right.json()["detail"]["error"]["type"] == "rate_limited"
    # What anyone may read needs no password, and the blocklist does not hold it back.
    assert coarse.status_code == free_grain.status_code == 200
    assert [call["grain"] for _, call in builds] == [None, 5_000]


@pytest.mark.asyncio
async def test_a_missing_password_counts_nothing(monkeypatch, tmp_path, builds, small_limits):
    """A shared link to a fine history opens the page, which asks once without the password.

    That request guessed nothing, and counting it would block every reader
    behind the same address, their API keys too.
    """
    _publish(monkeypatch, tmp_path)
    _settings(monkeypatch, OPENINFRA_HISTORY_PASSWORD=PASSWORD)
    async with _reader(_db()) as client:
        for _ in range(THRESHOLD + 1):
            assert (await client.get(FINE)).status_code == 401
            assert (await client.get(FINE, headers=_password(""))).status_code == 401
        right = await client.get(FINE, headers=_password(PASSWORD))

    assert await is_ip_blocked(READER) == (False, 0)
    assert right.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "password", "refusal"),
    [
        ("hours=24&grain=5", None, "openinfra_fine_history_off"),
        ("hours=24&grain=1", PASSWORD, "openinfra_admin_only"),
    ],
    ids=["no-password-set", "one-second-points"],
)
async def test_a_history_refused_for_another_reason_counts_nothing(
    monkeypatch, tmp_path, builds, small_limits, query, password, refusal
):
    _publish(monkeypatch, tmp_path)
    if password is None:
        _settings(monkeypatch)
    else:
        _settings(monkeypatch, OPENINFRA_HISTORY_PASSWORD=password)
    async with _reader(_db()) as client:
        for _ in range(THRESHOLD + 1):
            resp = await client.get(
                f"/public-openinfra/history?{query}", headers=_password(WRONG_PASSWORD)
            )
            assert resp.status_code == 403
            assert resp.json()["detail"]["error"]["type"] == refusal

    assert await is_ip_blocked(READER) == (False, 0)
    assert builds == []


@pytest.mark.parametrize(("hours", "ttl"), [(0.25, 5), (1, 20), (2, 30), (168, 30)])
def test_a_history_is_reused_for_the_spacing_of_its_points(hours, ttl):
    assert openinfra.history_ttl(hours) == ttl


@pytest.mark.asyncio
async def test_a_node_that_never_reported_is_not_found(monkeypatch, tmp_path, builds):
    _publish(monkeypatch, tmp_path)
    conn = FakeConn(nodes=("node-a",))
    db = _db(conn)
    async with AsyncClient(transport=ASGITransport(app=_app(db)), base_url="http://test") as client:
        misses = [await client.get(f"/public-openinfra/history?node=made-up-{i}") for i in range(5)]
    assert {resp.status_code for resp in misses} == {404}
    # Refused from memory: one read of the host list, no history built.
    assert conn.node_reads == 1
    assert builds == []


@pytest.mark.parametrize(
    ("raw", "hours"),
    [
        (None, 2.0),
        ("abc", 2.0),
        ("nan", 2.0),
        ("0", 0.25),
        ("0.3", 0.5),
        ("1.3", 2.0),
        ("24", 24.0),
        ("100", 168.0),
    ],
)
def test_history_hours(raw, hours):
    assert openinfra.history_hours(raw) == hours


@pytest.mark.asyncio
async def test_a_very_long_node_is_refused(monkeypatch, tmp_path, builds):
    _publish(monkeypatch, tmp_path)
    resp = await _call(_db(), "GET", f"/public-openinfra/history?node={'x' * 201}")
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_no_database_is_a_503(monkeypatch, tmp_path, builds):
    _publish(monkeypatch, tmp_path)
    db = None
    assert (await _call(db, "GET", "/public-openinfra")).status_code == 503


@pytest.mark.asyncio
async def test_a_failed_read_is_a_503_and_is_not_cached(monkeypatch, tmp_path):
    _publish(monkeypatch, tmp_path)
    attempts = []

    async def failing(conn, **kwargs):
        attempts.append(1)
        raise RuntimeError("down")

    monkeypatch.setattr(dashboard, "build_dashboard", failing)
    db = _db()
    assert (await _call(db, "GET", "/public-openinfra")).status_code == 503
    assert (await _call(db, "GET", "/public-openinfra")).status_code == 503
    assert len(attempts) == 2


# --- ingest ------------------------------------------------------------------

SNAPSHOT = {
    "node": {"id": "node-a", "cpu": {"cpu_util_pct": 5}},
    "gpus": [{"index": 0, "utilization_pct": 10}, {"index": 1}],
    "sglang": [{"server": {"id": "chat-a"}, "metrics": {"num_running_reqs": 2}}],
}


async def _ingest(conn: FakeConn | None = None, *, body=None, headers=None, **kwargs):
    content = json.dumps(SNAPSHOT if body is None else body)
    return await _call(
        _db(conn),
        "POST",
        "/internal/openinfra/ingest",
        content=content,
        headers={"Content-Type": "application/json", **(headers or {})},
        **kwargs,
    )


@pytest.mark.asyncio
async def test_ingest_is_absent_without_a_token(monkeypatch):
    _settings(monkeypatch)
    resp = await _ingest(headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 404
    assert resp.json()["detail"]["error"]["type"] == "openinfra_ingest_not_configured"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}, {"x-ingest-token": "no"}],
)
async def test_ingest_refuses_a_missing_or_wrong_token(monkeypatch, headers):
    _settings(monkeypatch, OPENINFRA_INGEST_TOKEN=TOKEN)
    conn = FakeConn()
    resp = await _ingest(conn, headers=headers)
    assert resp.status_code == 401
    assert conn.statements == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": f"Bearer {TOKEN}"},
        {"Authorization": f"bearer {TOKEN}"},
        {"x-ingest-token": TOKEN},
    ],
)
async def test_ingest_stores_a_snapshot(monkeypatch, headers):
    _settings(monkeypatch, OPENINFRA_INGEST_TOKEN=f"  {TOKEN}  ")
    conn = FakeConn()
    resp = await _ingest(conn, headers=headers)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "gpus": 2, "sglang": 1}
    written = " ".join(conn.statements)
    for table in ("openinfra_nodes", "openinfra_gpus", "openinfra_engines", "cpu_samples"):
        assert table in written


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "message"),
    [
        ([], "body must be an object"),
        ({}, "body must include node, gpus, or sglang"),
        ({"gpus": [{"index": 0}]}, "node is required when ingesting gpus"),
        ({"node": {"hostname": "x"}}, "node.id is required"),
        ({"node": {"id": "a"}, "gpus": [{"index": 1.5}]}, "gpu.index must be"),
        ({"sglang": {"server": {"id": "e"}}}, "sglang requires metrics or prometheus text"),
        (
            {
                "sglang": {
                    "server": {"id": "e"},
                    "prometheus": "\n".join(f'vllm:x{{model_name="m{i}"}} 1' for i in range(17)),
                }
            },
            "sglang.prometheus names more than 16 models",
        ),
    ],
)
async def test_ingest_refuses_a_body_of_the_wrong_shape(monkeypatch, body, message):
    _settings(monkeypatch, OPENINFRA_INGEST_TOKEN=TOKEN)
    conn = FakeConn()
    resp = await _ingest(conn, body=body, headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 400
    assert message in resp.json()["detail"]["error"]["message"]
    assert conn.statements == []


@pytest.mark.asyncio
async def test_ingest_refuses_text_that_is_not_json(monkeypatch):
    _settings(monkeypatch, OPENINFRA_INGEST_TOKEN=TOKEN)
    resp = await _call(
        _db(),
        "POST",
        "/internal/openinfra/ingest",
        content=b"{not json",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_ingest_refuses_an_oversized_body(monkeypatch):
    _settings(monkeypatch, OPENINFRA_INGEST_TOKEN=TOKEN)
    big = {"node": {"id": "a", "metadata": "x" * (openinfra.MAX_BODY_BYTES + 1)}}
    resp = await _ingest(body=big, headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 413


@pytest.mark.asyncio
async def test_ingest_without_a_database_is_a_503(monkeypatch):
    _settings(monkeypatch, OPENINFRA_INGEST_TOKEN=TOKEN)
    db = None
    resp = await _call(
        db,
        "POST",
        "/internal/openinfra/ingest",
        content=json.dumps(SNAPSHOT),
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert resp.status_code == 503


# --- export ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_export_needs_an_administrator():
    resp = await _call(_db(), "GET", "/admin/openinfra/export")
    assert resp.status_code == 401
    assert "content-disposition" not in resp.headers


@pytest.mark.asyncio
async def test_export_is_an_attachment(monkeypatch):
    seen = {}

    async def fake_export(conn, days, **kwargs):
        seen["days"] = days
        seen["grain"] = kwargs["grain"]
        return {"exported_at": 1_800_000_000_000, "days": 14, "servers": []}

    monkeypatch.setattr(dashboard, "build_export", fake_export)
    app = _app(_db())
    app.dependency_overrides[verify_admin_access] = lambda: "admin-id"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/admin/openinfra/export?days=14")
        too_many = await client.get("/admin/openinfra/export?days=31")
    assert resp.status_code == 200
    assert seen == {"days": 14, "grain": None}
    assert resp.headers["content-disposition"] == (
        'attachment; filename="openinfra-export-14d-2027-01-15.json"'
    )
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json()["servers"] == []
    assert too_many.status_code == 422


@pytest.mark.asyncio
async def test_export_follows_the_chosen_grain(monkeypatch):
    seen = []

    async def fake_export(conn, days, **kwargs):
        seen.append((days, kwargs["grain"]))
        return {"exported_at": 1_800_000_000_000, "days": days, "servers": []}

    monkeypatch.setattr(dashboard, "build_export", fake_export)
    app = _app(_db())
    app.dependency_overrides[verify_admin_access] = lambda: "admin-id"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        minute = await client.get("/admin/openinfra/export?days=7&grain=60")
        auto = await client.get("/admin/openinfra/export?days=7&grain=auto")
        second = await client.get("/admin/openinfra/export?days=1&grain=1")
        too_fine = await client.get("/admin/openinfra/export?days=7&grain=5")
        unknown = await client.get("/admin/openinfra/export?days=7&grain=7")
    assert minute.status_code == auto.status_code == second.status_code == 200
    # One-second points over a day is the most a series may have.
    assert seen == [(7, 60_000), (7, None), (1, 1_000)]
    assert minute.headers["content-disposition"] == (
        'attachment; filename="openinfra-export-7d-60s-2027-01-15.json"'
    )
    assert auto.headers["content-disposition"] == (
        'attachment; filename="openinfra-export-7d-2027-01-15.json"'
    )
    assert too_fine.status_code == 400
    assert unknown.status_code == 400


# --- an administrator's history ------------------------------------------------


@pytest.mark.asyncio
async def test_admin_history_needs_an_administrator(builds):
    resp = await _call(_db(), "GET", "/admin/openinfra/history?hours=2&grain=1")
    assert resp.status_code == 401
    assert builds == []


@pytest.mark.asyncio
async def test_admin_history_serves_one_second_points_without_the_password(monkeypatch, builds):
    _settings(monkeypatch)
    app = _app(_db())
    app.dependency_overrides[verify_admin_access] = lambda: "admin-id"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        short = await client.get("/admin/openinfra/history?hours=2&grain=1")
        day = await client.get("/admin/openinfra/history?hours=24&grain=1&node=node-a")
        coarse = await client.get("/admin/openinfra/history?hours=24&grain=5")
        auto = await client.get("/admin/openinfra/history?hours=168")
        too_many = await client.get("/admin/openinfra/history?hours=48&grain=1")
        stranger = await client.get("/admin/openinfra/history?hours=2&grain=1&node=node-z")
        unknown = await client.get("/admin/openinfra/history?grain=7")
    assert short.status_code == day.status_code == coarse.status_code == auto.status_code == 200
    assert short.headers["cache-control"] == "private, max-age=1"
    assert day.headers["cache-control"] == "private, max-age=30"
    assert builds == [
        ("history", {"hours": 2.0, "grain": 1_000, "node": "", "retired": ()}),
        ("history", {"hours": 24.0, "grain": 1_000, "node": "node-a", "retired": ()}),
        ("history", {"hours": 24.0, "grain": 5_000, "node": "", "retired": ()}),
        ("history", {"hours": 168.0, "grain": None, "node": "", "retired": ()}),
    ]
    assert too_many.status_code == 400
    assert stranger.status_code == 404
    assert unknown.status_code == 400


@pytest.mark.asyncio
async def test_admin_history_without_a_database_is_a_503():
    app = _app(None)
    app.dependency_overrides[verify_admin_access] = lambda: "admin-id"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/admin/openinfra/history?hours=2&grain=1")
    assert resp.status_code == 503
