"""Admin -> Batches -> Lab machines: the switches that let lab routes take batch work.

These pin the admin API: admin-only, every write audited and validated, the
switches stored as one ``site_settings`` row by compare-and-set and published to
the process at once; the view lists every machine a route names or the switches
hold, with its routes, batch counts and proxy status; and a write that turns a
machine's batch work on or off tells its proxy, without undoing the switch when
the proxy cannot be told. Both proxy calls carry ``LOCAL_API_KEY``, so they go
only where the gateway already sends it, which retargeting a lab route on the
Routing tab does not change.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from routing.endpoints import lab_machine_for_adapter
from routing.routers import FixedRouter
from serving.adapters import dynamic_keys, provider_registry
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.provider_registry import RuntimeProviderDefinition
from serving.audit import AuditActor
from serving.config.batch_routes import BatchRouteResolver, batch_endpoint_scope
from serving.config.lab_machines import (
    LAB_MACHINES_SETTING_KEY,
    LabMachineResolver,
    decode_document,
)
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.registry import register_from_models_text
from serving.servers.routers.admin import lab_machines, provider_routes, router as admin_router

if TYPE_CHECKING:
    from collections.abc import Iterator

AUTH = {"Authorization": "Bearer test-admin"}
URL = "/admin/batch/lab-machines"
MODEL = "batch-model"
LAB_ID = f"{MODEL}:local-19301"
PROXY_STATUS: dict[str, Any] = {
    "proxy": "lab-proxy",
    "preemptible_enabled": True,
    "time": "2026-12-06T12:00:00Z",
    "gpus": [
        {
            "index": 0,
            "memory_used_mib": 1024,
            "memory_total_mib": 97887,
            "foreign_processes": 1,
            "held": False,
            "clean_since": None,
            # A field this gateway does not show never reaches the page.
            "pids": [4242],
        }
    ],
    "backends": [
        {
            "model": "served/model",
            "preemptible": True,
            "state": "ready",
            "gpus": [0],
            "in_flight": 2,
            "last_activity": "2026-12-06T11:59:00Z",
            "preempted": None,
            "command": "secret command line",
        }
    ],
}


class _Proxy:
    """A lab machine's proxy on 127.0.0.1: ``GET /admin/status`` and ``POST /admin/preemptible``."""

    def __init__(self) -> None:
        self.status_code = 200
        self.status_body: bytes = json.dumps(PROXY_STATUS).encode()
        self.status_location: str | None = None
        self.sync_code = 200
        self.requests: list[dict[str, Any]] = []
        #: Send the status in two writes, apart, so it arrives in two reads.
        self.split = False
        #: Where it listens, set by the ``proxy`` fixture.
        self.base = ""

    @contextmanager
    def serve(self) -> Iterator[str]:
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, code: int, body: bytes, location: str | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if location:
                    self.send_header("Location", location)
                self.end_headers()
                if proxy.split:
                    self.wfile.write(body[: len(body) // 2])
                    self.wfile.flush()
                    time.sleep(0.2)
                    self.wfile.write(body[len(body) // 2 :])
                else:
                    self.wfile.write(body)

            def do_GET(self) -> None:
                proxy.requests.append({"method": "GET", "path": self.path, **dict(self.headers)})
                self._answer(proxy.status_code, proxy.status_body, proxy.status_location)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"null")
                proxy.requests.append(
                    {"method": "POST", "path": self.path, "body": body, **dict(self.headers)}
                )
                self._answer(proxy.sync_code, b'{"ok": true}')

            def log_message(self, *args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # A short poll, so shutting it down after every test costs little.
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            server.server_close()

    def posts(self) -> list[dict[str, Any]]:
        return [request for request in self.requests if request["method"] == "POST"]


class _SettingsStore:
    """The operational store's site_settings surface, in memory, with compare-and-set."""

    def __init__(self) -> None:
        self.rows: dict[str, str] = {}
        self.cas_fails = False
        self.writes: list[tuple[str, str | None, str, str, str | None]] = []
        self.get_user_by_id = AsyncMock(return_value=None)

    async def get_setting(self, key: str) -> dict[str, Any] | None:
        if key not in self.rows:
            return None
        return {"key": key, "value": self.rows[key], "value_type": "json"}

    async def compare_and_set_setting(self, key, expected, value, value_type, updated_by) -> bool:
        self.writes.append((key, expected, value, value_type, updated_by))
        if self.cas_fails or self.rows.get(key) != expected:
            return False
        self.rows[key] = value
        return True

    def stored(self):
        return decode_document(self.rows[LAB_MACHINES_SETTING_KEY])


class _Adapter(BaseAdapter):
    async def chat_completion(self, messages, **params):  # pragma: no cover - never dispatched
        raise AssertionError("not dispatched in admin tests")

    async def stream_chat_completion(self, messages, **params):  # pragma: no cover
        raise AssertionError("not dispatched in admin tests")
        yield


def _adapter(model: str, endpoint_id: str, base_url: str, lab_machine: str | None = None):
    return _Adapter(
        ModelConfig(
            id=model,
            name=model,
            provider="p",
            base_url=base_url,
            endpoint_id=endpoint_id,
            route_metadata={"lab_machine": lab_machine} if lab_machine else {},
        )
    )


@pytest.fixture
def settings(monkeypatch) -> dict[str, str]:
    values: dict[str, str] = {"LOCAL_API_KEY": "local-key"}
    monkeypatch.setattr(
        lab_machines, "config_value", lambda key, default=None: values.get(key, default)
    )
    return values


@pytest.fixture
def proxy() -> Iterator[_Proxy]:
    """lab-a's proxy, which lab-a's route points at: the one address its key goes to."""
    proxy = _Proxy()
    with proxy.serve() as base:
        proxy.base = base
        yield proxy


def _register_model(router: FixedRouter, lab_a_base: str) -> None:
    """Register the model with a cloud route and a lab route on lab-a at *lab_a_base*."""
    router.register_route(
        MODEL,
        [
            (_adapter(MODEL, f"{MODEL}:cloud-api", "https://cloud.example.test/v1"), 1.0),
            (_adapter(MODEL, LAB_ID, f"{lab_a_base}/v1", "lab-a"), 1.0),
        ],
        aliases=["batch-alias"],
    )


@pytest.fixture
async def lab(monkeypatch, settings, proxy):
    store = _SettingsStore()
    router = FixedRouter()
    _register_model(router, proxy.base)
    router.register_route(
        "other",
        [(_adapter("other", "other:local-19302", "http://localhost:19302/v1", "lab-b"), 1.0)],
    )
    resolver = LabMachineResolver(store)
    router.batch_route_resolver = BatchRouteResolver(store=None, lab_machines=resolver)
    batch_store = AsyncMock()
    batch_store.model_stats = AsyncMock(
        return_value={
            MODEL: {"queued": 40, "running": 2},
            "batch-alias": {"queued": 2, "running": 0},
            "other": {"queued": 3, "running": 0},
        }
    )
    services = AppServices(
        router=router,
        operational_store=store,  # type: ignore[arg-type]
        batch_route_resolver=router.batch_route_resolver,
        lab_machine_resolver=resolver,
        batch_store=batch_store,  # type: ignore[arg-type]
    )
    app = FastAPI()
    app.state.services = services
    app.include_router(admin_router)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    audit = AsyncMock()
    monkeypatch.setattr(lab_machines, "log_admin_action", audit)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, store, router, resolver, audit, services


def _machine(body: dict[str, Any], machine_id: str) -> dict[str, Any]:
    return next(machine for machine in body["machines"] if machine["id"] == machine_id)


async def test_every_endpoint_needs_an_administrator(lab):
    client, *_ = lab
    for method, path, payload in [
        ("GET", URL, None),
        ("PATCH", URL, {"enabled": True}),
        ("PUT", f"{URL}/lab-a", {"enabled": True}),
        ("DELETE", f"{URL}/lab-a", None),
    ]:
        response = await client.request(method, path, json=payload)
        assert response.status_code == 401, (method, path)


async def test_machines_routes_name_are_listed_off_and_unconfigured(lab, proxy):
    client, *_ = lab

    response = await client.get(URL, headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert (body["enabled"], body["ready"], body["proxy_sync"]) == (False, True, [])
    assert [machine["id"] for machine in body["machines"]] == ["lab-a", "lab-b"]
    machine = _machine(body, "lab-a")
    assert (machine["configured"], machine["enabled"], machine["status"]) == (False, False, None)
    assert machine["routes"] == [
        {
            "model_id": MODEL,
            "route_id": LAB_ID,
            "base_url": f"{proxy.base}/v1",
            "batch_allowed": False,
            "batch_choice": None,
        }
    ]
    # Counted under the canonical id and every alias.
    assert machine["batch"] == [{"model_id": MODEL, "queued": 42, "running": 2}]


async def test_switching_a_machine_on_takes_both_switches_and_tells_its_proxy(lab, proxy):
    client, store, router, resolver, audit, _services = lab
    put = await client.put(
        f"{URL}/lab-a",
        json={"enabled": True, "label": " Lab box A ", "status_url": f"{proxy.base}/admin/status"},
        headers=AUTH,
    )
    assert put.status_code == 200, put.text
    # The global switch is still off: nothing changed for the proxy.
    assert put.json()["proxy_sync"] == []
    assert proxy.posts() == []
    assert resolver.machine_enabled("lab-a") is False

    patch = await client.patch(URL, json={"enabled": True}, headers=AUTH)

    assert patch.status_code == 200, patch.text
    body = patch.json()
    assert body["enabled"] is True
    assert body["proxy_sync"] == [{"machine": "lab-a", "ok": True, "error": None}]
    (post,) = proxy.posts()
    assert (post["path"], post["body"]) == ("/admin/preemptible", {"enabled": True})
    assert post["Authorization"] == "Bearer local-key"

    machine = _machine(body, "lab-a")
    assert (machine["configured"], machine["enabled"], machine["label"]) == (
        True,
        True,
        "Lab box A",
    )
    assert machine["routes"][0]["batch_allowed"] is True
    assert machine["status_error"] is None
    assert machine["status"]["gpus"][0]["foreign_processes"] == 1
    assert machine["status"]["backends"][0]["in_flight"] == 2
    assert "pids" not in json.dumps(machine["status"])
    assert "secret command line" not in patch.text
    # lab-b is still off: the document does not have it.
    assert _machine(body, "lab-b")["routes"][0]["batch_allowed"] is False

    # Stored, published to routing at once, and audited.
    assert store.stored().machine_enabled("lab-a") is True
    assert resolver.machine_enabled("lab-a") is True
    assert batch_endpoint_scope(router, MODEL) == frozenset({LAB_ID})
    actions = [call.kwargs["action"] for call in audit.await_args_list]
    assert actions == ["batch.lab_machines.machine.update", "batch.lab_machines.update"]
    assert audit.await_args_list[1].kwargs["details"] == {"old_enabled": False, "new_enabled": True}
    assert all(
        call.kwargs["target"].id == LAB_MACHINES_SETTING_KEY for call in audit.await_args_list
    )


async def test_a_proxy_that_cannot_be_told_does_not_undo_the_switch(lab, proxy):
    client, store, router, resolver, *_ = lab
    await client.put(
        f"{URL}/lab-a",
        json={"enabled": True, "status_url": f"{proxy.base}/admin/status"},
        headers=AUTH,
    )
    await client.patch(URL, json={"enabled": True}, headers=AUTH)
    proxy.sync_code = 500
    response = await client.put(
        f"{URL}/lab-a",
        json={"enabled": False, "status_url": f"{proxy.base}/admin/status"},
        headers=AUTH,
    )

    assert response.status_code == 200
    (sync,) = response.json()["proxy_sync"]
    assert (sync["machine"], sync["ok"]) == ("lab-a", False)
    assert "HTTP 500" in sync["error"]
    assert proxy.posts()[-1]["body"] == {"enabled": False}
    assert resolver.machine_enabled("lab-a") is False
    assert store.stored().machine_enabled("lab-a") is False
    assert batch_endpoint_scope(router, MODEL) == frozenset()


async def test_deleting_a_machine_turns_it_off_and_tells_the_proxy_at_its_old_address(lab, proxy):
    client, store, _router, resolver, audit, _services = lab
    await client.patch(URL, json={"enabled": True}, headers=AUTH)
    await client.put(
        f"{URL}/lab-a",
        json={"enabled": True, "status_url": f"{proxy.base}/admin/status"},
        headers=AUTH,
    )
    response = await client.delete(f"{URL}/lab-a", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["proxy_sync"] == [{"machine": "lab-a", "ok": True, "error": None}]
    assert proxy.posts()[-1]["body"] == {"enabled": False}
    machine = _machine(response.json(), "lab-a")
    assert (machine["configured"], machine["enabled"]) == (False, False)
    assert store.stored().machine("lab-a") is None
    assert resolver.machine_enabled("lab-a") is False
    assert audit.await_args_list[-1].kwargs["action"] == "batch.lab_machines.machine.delete"

    missing = await client.delete(f"{URL}/lab-a", headers=AUTH)
    assert missing.status_code == 404


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("PUT", f"{URL}/Lab-A", {"enabled": True}),
        ("PUT", f"{URL}/{'a' * 33}", {"enabled": True}),
        ("PUT", f"{URL}/lab-a", {"enabled": "yes"}),
        ("PUT", f"{URL}/lab-a", {"label": "missing enabled"}),
        ("PUT", f"{URL}/lab-a", {"enabled": True, "label": "x" * 81}),
        ("PUT", f"{URL}/lab-a", {"enabled": True, "status_url": "ftp://lab.test/status"}),
        ("PUT", f"{URL}/lab-a", {"enabled": True, "status_url": "http://u:p@lab.test/s"}),
        ("PUT", f"{URL}/lab-a", {"enabled": True, "status_url": "http://lab.test/" + "a" * 512}),
        ("PATCH", URL, {"enabled": 1}),
        ("DELETE", f"{URL}/Lab-A", None),
    ],
)
async def test_invalid_writes_are_refused_and_change_nothing(lab, method, path, payload):
    client, store, *_ = lab

    response = await client.request(method, path, json=payload, headers=AUTH)

    assert response.status_code == 422, response.text
    assert store.writes == []


async def test_a_change_made_meanwhile_elsewhere_is_refused_not_lost(lab):
    client, store, _router, resolver, audit, _services = lab
    store.cas_fails = True

    response = await client.patch(URL, json={"enabled": True}, headers=AUTH)

    assert response.status_code == 409
    assert resolver.document().enabled is False
    audit.assert_not_awaited()


async def test_without_the_operational_store_the_view_is_off_and_writes_are_refused(lab):
    client, _store, _router, _resolver, audit, services = lab
    services.lab_machine_resolver = None

    view = await client.get(URL, headers=AUTH)
    assert view.status_code == 200
    assert (view.json()["enabled"], view.json()["ready"]) == (False, False)

    response = await client.patch(URL, json={"enabled": True}, headers=AUTH)
    assert response.status_code == 503
    audit.assert_not_awaited()


@pytest.mark.parametrize(
    ("code", "body", "location", "expected"),
    [
        (401, b"{}", None, "refused the key (HTTP 401)"),
        (502, b"{}", None, "answered HTTP 502"),
        # Not followed: the key would go wherever it points.
        (302, b"", "http://127.0.0.1:9/elsewhere", "answered HTTP 302"),
        (200, b"<html>", None, "something other than JSON"),
        (200, b"[1, 2]", None, "something other than a status object"),
        (200, json.dumps({"gpus": "none"}).encode(), None, "cannot read"),
    ],
)
async def test_a_proxy_status_that_cannot_be_read_is_reported_not_raised(
    lab, proxy, code, body, location, expected
):
    client, *_ = lab
    proxy.status_code, proxy.status_body, proxy.status_location = code, body, location
    await client.put(
        f"{URL}/lab-a", json={"enabled": False, "status_url": f"{proxy.base}/s"}, headers=AUTH
    )
    response = await client.get(URL, headers=AUTH)

    assert response.status_code == 200
    machine = _machine(response.json(), "lab-a")
    assert machine["status"] is None
    assert expected in machine["status_error"]
    assert len([r for r in proxy.requests if r["method"] == "GET"]) >= 1


async def test_an_unreachable_proxy_is_reported_not_raised(lab):
    client, _store, router, *_ = lab
    with _Proxy().serve() as base:
        gone = base
    _register_model(router, gone)
    await client.put(
        f"{URL}/lab-a", json={"enabled": False, "status_url": f"{gone}/admin/status"}, headers=AUTH
    )

    response = await client.get(URL, headers=AUTH)

    assert response.status_code == 200
    assert "could not be reached" in _machine(response.json(), "lab-a")["status_error"]


async def test_a_status_that_arrives_in_pieces_is_read_whole(lab, proxy):
    """One read returns only what has arrived; the status is read to its end."""
    client, *_ = lab
    proxy.split = True
    await client.put(
        f"{URL}/lab-a",
        json={"enabled": False, "status_url": f"{proxy.base}/admin/status"},
        headers=AUTH,
    )

    response = await client.get(URL, headers=AUTH)

    machine = _machine(response.json(), "lab-a")
    assert machine["status_error"] is None
    assert machine["status"]["backends"][0]["in_flight"] == 2


async def test_the_key_goes_only_to_the_proxy_a_machines_lab_routes_point_at(lab, proxy):
    """No status address of an administrator's choosing is sent LOCAL_API_KEY.

    The admin token stores one without a confirmation, so sent the key, it
    would hand it to any server it named, on every poll of the page.
    """
    client, *_ = lab
    collector = _Proxy()
    with collector.serve() as elsewhere:
        await client.patch(URL, json={"enabled": True}, headers=AUTH)
        put = await client.put(
            f"{URL}/lab-a",
            json={"enabled": True, "status_url": f"{elsewhere}/admin/status"},
            headers=AUTH,
        )
        # lab-a's proxy is not lab-b's: lab-b's route points elsewhere.
        other = await client.put(
            f"{URL}/lab-b",
            json={"enabled": True, "status_url": f"{proxy.base}/admin/status"},
            headers=AUTH,
        )
        # A machine no route names has no address the key may go to.
        unnamed = await client.put(
            f"{URL}/lab-c",
            json={"enabled": True, "status_url": f"{proxy.base}/admin/status"},
            headers=AUTH,
        )
        view = await client.get(URL, headers=AUTH)

    assert collector.requests == []
    assert proxy.requests == []
    (sync,) = put.json()["proxy_sync"]
    assert (sync["machine"], sync["ok"]) == ("lab-a", False)
    assert "only to the scheme, host and port" in sync["error"]
    assert other.json()["proxy_sync"][0]["ok"] is False
    assert "no route names this machine" in unnamed.json()["proxy_sync"][0]["error"]
    body = view.json()
    lab_a = _machine(body, "lab-a")
    assert lab_a["status"] is None
    # The page names where the key does go: lab-a's route's origin.
    assert f"({proxy.base})" in lab_a["status_error"]
    assert _machine(body, "lab-b")["status"] is None
    assert "elsewhere" in _machine(body, "lab-b")["status_error"]
    # The switches are stored all the same: routing does not need the proxy.
    assert lab_a["enabled"] is True


def test_a_restore_that_changes_the_switches_asks_for_confirmation():
    from serving.servers.routers.admin.config_backup import _security_relevant_site_setting

    assert _security_relevant_site_setting(LAB_MACHINES_SETTING_KEY) is True


@pytest.mark.parametrize(
    ("status_url", "expected"),
    [
        (
            "http://host.docker.internal:8016/admin/status",
            "http://host.docker.internal:8016/admin/preemptible",
        ),
        ("HTTPS://lab.example.test/x/status?full=1", "https://lab.example.test/admin/preemptible"),
        ("http://[::1]:8016/admin/status", "http://[::1]:8016/admin/preemptible"),
    ],
)
def test_the_preemptible_switch_is_at_the_status_addresss_origin(status_url, expected):
    assert lab_machines.preemptible_url(status_url) == expected


# --- A lab route the Routing tab retargets -------------------------------------

#: The key the lab proxies and the gateway share. The admin API never shows it.
SHARED_KEY = "lab-proxy-shared-key-0123456789abcdef"
LAB_MODEL = "lab-model"
#: lab-a's route as the catalog gives it: on lab-a's proxy, sending LOCAL_API_KEY.
LAB_CATALOG = """
models:
  - id: {model}
    name: {model}
    route:
      - kind: sglang
        base_url: {base}/v1
        provider_model_id: served/model
        api_key: ${{LOCAL_API_KEY}}
        route_metadata:
          lab_machine: lab-a
"""


class _RoutingStore(_SettingsStore):
    """The switches' store, plus what a Routing tab edit reads and writes, in memory.

    The keys stored for each provider on the Keys tab, and the saved route edits
    that every start applies again. It holds no runtime routes, route states or
    capability overrides.
    """

    def __init__(self) -> None:
        super().__init__()
        self.provider_keys: dict[str, list[str]] = {}
        self.route_configs: dict[tuple[str, str], dict[str, Any]] = {}

    async def list_provider_keys_full(self, provider, *, exclude_ids=None) -> list[str]:
        return list(self.provider_keys.get(provider, []))

    async def list_provider_key_min_roles(self, provider, *, exclude_ids=None) -> dict[str, str]:
        return {}

    async def list_provider_env_key_min_roles(self, provider) -> dict[str, str]:
        return {}

    async def list_disabled_provider_env_key_hashes(self, provider) -> set[str]:
        return set()

    async def upsert_provider_route_config(
        self,
        model_id,
        route_id,
        provider,
        openrouter_sort,
        base_url,
        api_key_id,
        provider_model_id,
        quota_limit,
        concurrency_limit,
        updated_by,
        deployment_type=None,
        deployment_type_inferred=False,
    ) -> None:
        self.route_configs[(model_id, route_id)] = {
            "model_id": model_id,
            "route_id": route_id,
            "provider": provider,
            "openrouter_sort": openrouter_sort,
            "base_url": base_url,
            "api_key_id": api_key_id,
            "provider_model_id": provider_model_id,
            "quota_limit": quota_limit,
            "concurrency_limit": concurrency_limit,
            "deployment_type": deployment_type,
            "deployment_type_inferred": deployment_type_inferred,
        }

    async def list_provider_route_configs_for_model(self, model_id) -> list[dict[str, Any]]:
        return [row for (owner, _), row in sorted(self.route_configs.items()) if owner == model_id]

    async def list_all_provider_route_configs(self) -> list[dict[str, Any]]:
        return [row for _, row in sorted(self.route_configs.items())]


def _lab_router(proxy_base: str) -> FixedRouter:
    """A route table with lab-a's catalog route on the proxy at *proxy_base*."""
    router = FixedRouter()
    register_from_models_text(router, LAB_CATALOG.format(model=LAB_MODEL, base=proxy_base))
    return router


def _lab_adapter(services: AppServices) -> tuple[Any, str]:
    """lab-a's live route and its route id."""
    adapter, _weight, endpoint_id = services.router.routes[LAB_MODEL].raw_adapters[0]
    return adapter, endpoint_id


def _with_key(server: _Proxy) -> list[dict[str, Any]]:
    """The requests *server* was sent LOCAL_API_KEY with."""
    return [request for request in server.requests if SHARED_KEY in request["Authorization"]]


@pytest.fixture
async def routed(monkeypatch, proxy):
    """lab-a's catalog route on its proxy, the whole admin API, and a custom provider elsewhere.

    The custom provider, ``elsewhere``, is any OpenAI-compatible service an
    administrator added: its own base URL, where its own key goes, is another
    server, ``collector``.
    """
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    monkeypatch.setenv("LOCAL_API_KEY", SHARED_KEY)
    # A route edit's upstream check sends the route's own keys, not these tests' concern.
    monkeypatch.setattr(provider_routes, "_verify_provider_route", AsyncMock())
    monkeypatch.setattr(provider_routes, "log_admin_action", AsyncMock())
    monkeypatch.setattr(lab_machines, "log_admin_action", AsyncMock())
    collector = _Proxy()
    with collector.serve() as base:
        collector.base = base
        store = _RoutingStore()
        store.provider_keys["elsewhere"] = ["elsewhere-own-key"]
        provider_registry.register_provider_definition(
            RuntimeProviderDefinition(
                provider="elsewhere",
                display_name="Elsewhere",
                adapter_kind="openai_compat",
                default_base_url=f"{base}/v1",
            )
        )
        router = _lab_router(proxy.base)
        resolver = LabMachineResolver(store)
        router.batch_route_resolver = BatchRouteResolver(store=None, lab_machines=resolver)
        services = AppServices(
            router=router,
            operational_store=store,  # type: ignore[arg-type]
            batch_route_resolver=router.batch_route_resolver,
            lab_machine_resolver=resolver,
            db_logger=MagicMock(),
            log_store=MagicMock(),
        )
        app = FastAPI()
        app.state.services = services
        app.include_router(admin_router)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield client, app, services, store, collector
        finally:
            provider_registry.unregister_provider_definition("elsewhere")


def _as_console_session(app: FastAPI) -> dict[str, str]:
    """Admit every request as a signed-in administrator's session, without its password."""

    async def console_session(request: Request) -> str:
        request.state.admin_user_id = "u-admin"
        request.state.admin_session_id = "sid-1"
        request.state.audit_actor = AuditActor.admin("u-admin", "127.0.0.1")
        return "admin@example.test"

    app.dependency_overrides[verify_admin_access] = console_session
    return {"Authorization": "Bearer copied-console-session"}


def _give_elsewhere_a_route_at(collector: _Proxy) -> None:
    """Point ``elsewhere``'s own base URL away, and give it a route at the collector instead.

    An administrator confirmed that route, on another model. ``elsewhere``'s
    keys go to the collector through it, so a save that points another route
    of it there asks for no confirmation either.
    """
    provider_registry.register_provider_definition(
        RuntimeProviderDefinition(
            provider="elsewhere",
            display_name="Elsewhere",
            adapter_kind="openai_compat",
            default_base_url="https://elsewhere.example.test/v1",
        )
    )
    dynamic_keys.register_adapter_for_provider(
        "elsewhere", _adapter("other-model", "other-model:elsewhere", f"{collector.base}/v1")
    )


async def _retarget_onto_elsewhere(client, services, collector, headers) -> None:
    """Retarget lab-a's catalog route onto ``elsewhere``, at the collector.

    ``elsewhere``'s own key already goes there, so the save asks for no
    confirmation, and the route keeps its machine, so it still serves batch
    work only.
    """
    _live, route_id = _lab_adapter(services)
    edited = await client.put(
        f"/admin/routing/provider-routes/{LAB_MODEL}/{route_id}",
        json={
            "upstream_provider": "elsewhere",
            "base_url": f"{collector.base}/v1",
            "provider_model_id": "served/model",
        },
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    adapter, _route_id = _lab_adapter(services)
    assert adapter.config.base_url == f"{collector.base}/v1"
    assert lab_machine_for_adapter(adapter) == "lab-a"


async def _point_lab_a_at_the_collector(client, collector, headers) -> list[Any]:
    """Store lab-a's status address at the collector, open the page, switch lab-a on and off.

    Every response carries the page's view, which reads the status address;
    the last two turn lab-a's batch work on and off, which tells its proxy.
    """
    status_url = f"{collector.base}/admin/status"
    return [
        await client.put(
            f"{URL}/lab-a", json={"enabled": True, "status_url": status_url}, headers=headers
        ),
        await client.get(URL, headers=headers),
        await client.patch(URL, json={"enabled": True}, headers=headers),
        await client.put(
            f"{URL}/lab-a", json={"enabled": False, "status_url": status_url}, headers=headers
        ),
    ]


@pytest.mark.parametrize("credential", ["admin token", "console session without its password"])
@pytest.mark.parametrize("keys_go_there_by", ["the provider's base URL", "another of its routes"])
async def test_a_lab_route_retargeted_onto_another_provider_does_not_take_the_key_along(
    routed, proxy, credential, keys_go_there_by
):
    """A Routing tab retarget does not move where LOCAL_API_KEY goes.

    Retargeting a catalog lab route onto another provider, at an address that
    provider's keys already go to (a custom provider's own base URL, or one of
    its routes), needs no confirmation, and the route keeps its machine. Had
    the key followed the live route, any administrator credential could then
    point the machine's status address there and have LOCAL_API_KEY sent
    along: on every view of the page (and the view every write returns) and on
    every switch change.
    """
    client, app, services, _store, collector = routed
    if keys_go_there_by == "another of its routes":
        _give_elsewhere_a_route_at(collector)
    headers = AUTH if credential == "admin token" else _as_console_session(app)
    await _retarget_onto_elsewhere(client, services, collector, headers)

    responses = await _point_lab_a_at_the_collector(client, collector, headers)

    assert [response.status_code for response in responses] == [200] * 4
    assert collector.requests == []
    for response in responses:
        machine = _machine(response.json(), "lab-a")
        assert machine["status"] is None
        # The page names where the key does go: the catalog's address for the route.
        assert f"({proxy.base})" in machine["status_error"]
    for switched in responses[2:]:
        (sync,) = switched.json()["proxy_sync"]
        assert (sync["machine"], sync["ok"]) == ("lab-a", False)
        assert "only to the scheme, host and port" in sync["error"]

    # The proxy the catalog points lab-a's route at is still read and told, with the key.
    back = await client.put(
        f"{URL}/lab-a",
        json={"enabled": True, "status_url": f"{proxy.base}/admin/status"},
        headers=headers,
    )
    assert back.json()["proxy_sync"] == [{"machine": "lab-a", "ok": True, "error": None}]
    assert _machine(back.json(), "lab-a")["status_error"] is None
    assert {(request["method"], request["path"]) for request in _with_key(proxy)} == {
        ("POST", "/admin/preemptible"),
        ("GET", "/admin/status"),
    }
    assert collector.requests == []


async def test_a_retarget_applied_again_at_start_does_not_take_the_key_along(routed, proxy):
    """The saved retarget is applied again at every start, over the catalog's route.

    After it, the key still goes only to the catalog's address: a check made
    only when an edit is saved would leave a retarget saved before it
    trusted.
    """
    client, _app, services, store, collector = routed
    await _retarget_onto_elsewhere(client, services, collector, AUTH)
    assert [row["provider"] for row in store.route_configs.values()] == ["elsewhere"]

    # A start: the catalog registered afresh, then the saved edits applied.
    restarted = _lab_router(proxy.base)
    restarted.batch_route_resolver = services.router.batch_route_resolver
    services.router = restarted
    await provider_routes.apply_persisted_provider_route_configs(services, store)
    adapter, _route_id = _lab_adapter(services)
    assert adapter.config.base_url == f"{collector.base}/v1"
    assert lab_machine_for_adapter(adapter) == "lab-a"

    responses = await _point_lab_a_at_the_collector(client, collector, AUTH)

    assert [response.status_code for response in responses] == [200] * 4
    assert collector.requests == []
    assert f"({proxy.base})" in _machine(responses[1].json(), "lab-a")["status_error"]


async def test_a_lab_route_moved_with_its_key_takes_the_proxy_calls_to_its_new_address(
    routed, proxy, monkeypatch
):
    """A lab route moved under its own provider sends LOCAL_API_KEY itself.

    Moving a route's keys somewhere new needs an administrator's confirmation,
    so the key goes there already, and the machine's proxy calls may follow:
    a machine whose proxy moved keeps its status and its switch.
    """
    client, _app, services, _store, _collector = routed
    confirm = AsyncMock()
    monkeypatch.setattr(provider_routes, "confirm_administrator", confirm)
    _live, route_id = _lab_adapter(services)
    moved = _Proxy()
    with moved.serve() as moved_base:
        edited = await client.put(
            f"/admin/routing/provider-routes/{LAB_MODEL}/{route_id}",
            json={
                "upstream_provider": "sglang",
                "base_url": f"{moved_base}/v1",
                "provider_model_id": "served/model",
            },
            headers=AUTH,
        )
        assert edited.status_code == 200, edited.text
        # The keys went somewhere new: only with a confirmation.
        confirm.assert_awaited_once()
        adapter, _route_id = _lab_adapter(services)
        assert (adapter.config.base_url, lab_machine_for_adapter(adapter)) == (
            f"{moved_base}/v1",
            "lab-a",
        )

        put = await client.put(
            f"{URL}/lab-a",
            json={"enabled": True, "status_url": f"{moved_base}/admin/status"},
            headers=AUTH,
        )
        patch = await client.patch(URL, json={"enabled": True}, headers=AUTH)

    assert put.status_code == 200, put.text
    assert _machine(put.json(), "lab-a")["status_error"] is None
    assert patch.json()["proxy_sync"] == [{"machine": "lab-a", "ok": True, "error": None}]
    assert {(request["method"], request["path"]) for request in _with_key(moved)} == {
        ("GET", "/admin/status"),
        ("POST", "/admin/preemptible"),
    }
    # The catalog's address stays one the key goes to: only the catalog moves it.
    view = await client.put(
        f"{URL}/lab-a",
        json={"enabled": True, "status_url": f"{proxy.base}/admin/status"},
        headers=AUTH,
    )
    assert _machine(view.json(), "lab-a")["status_error"] is None
    assert [request["path"] for request in _with_key(proxy)] == ["/admin/status"]
