"""Exercise the opt-in quota example over loopback sockets, without a database."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
import json
import socket
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from distributions.example import quota_extension
from serving.admin import provider_quotas

_REPO = Path(__file__).resolve().parents[4]
_SERVER = _REPO / "distributions/example/fixtures/fake-openai-provider/server.py"


@pytest.fixture(scope="module")
def fake_provider():
    spec = importlib.util.spec_from_file_location("_quota_example_fixture", _SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch):
    monkeypatch.setattr(provider_quotas, "_FETCHERS", {})
    monkeypatch.delenv("EXAMPLE_QUOTA_BASE_URL", raising=False)


@pytest.fixture
def start_server(fake_provider):
    servers = []

    def start(handler=None, *, quota=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler or fake_provider.FakeHandler)
        server.daemon_threads = True
        if quota is not None:
            server.quota_state = quota
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        servers.append((server, thread))
        return server

    yield start
    for server, thread in reversed(servers):
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _base_url(server):
    return f"http://127.0.0.1:{server.server_port}"


def _valid_payload():
    reset_at = (datetime.now(UTC) + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return {"used": 2, "limit": 10, "reset_at": reset_at.isoformat()}


@pytest.fixture
def response_server(fake_provider, start_server, monkeypatch):
    def start(body, *, status=200, content_type="application/json", headers=None, delay=0):
        requests = []

        class Handler(fake_provider.FakeHandler):
            def do_GET(self):
                requests.append((self.path, dict(self.headers)))
                if delay:
                    time.sleep(delay)
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(body)
                self.close_connection = True

        server = start_server(Handler)
        monkeypatch.setenv("EXAMPLE_QUOTA_BASE_URL", _base_url(server))
        return server, requests

    return start


def _assert_error(results, error):
    assert len(results) == 1
    card = results[0]
    assert card.name == "example_quota"
    assert card.display_name == "Example Quota"
    assert card.ok is False
    assert card.error == error
    assert card.usages == []
    assert card.key_configured is False
    assert card.key_masked == "Local simulation (no credentials)"
    assert card.key_ref is None
    assert card.fetched_at.utcoffset() == timedelta(0)


def test_import_does_not_register_or_make_requests(monkeypatch):
    def unexpected_network(*args, **kwargs):
        pytest.fail("import and registration must not make requests")

    monkeypatch.setattr(quota_extension.aiohttp, "ClientSession", unexpected_network)
    importlib.reload(quota_extension)
    assert provider_quotas.registered_quota_fetchers() == []
    quota_extension.register()
    spec = provider_quotas.quota_fetcher("example_quota")
    assert spec.display_name == "Example Quota"
    assert spec.fetch is quota_extension.fetch
    assert provider_quotas.registered_quota_fetchers() == [spec]
    with pytest.raises(ValueError, match="already registered"):
        quota_extension.register()


@pytest.mark.parametrize(
    "base_url,error",
    [
        ("", "not_configured"),
        ("file:///usage", "invalid_base_url"),
        ("http://user:sensitive-detail@localhost", "invalid_base_url"),
        ("http://localhost/?token=sensitive-detail", "invalid_base_url"),
        ("http://localhost/v1", "invalid_base_url"),
        ("http://localhost:invalid", "invalid_base_url"),
    ],
)
async def test_unconfigured_or_invalid_base_never_makes_requests(monkeypatch, base_url, error):
    session_class = MagicMock(side_effect=AssertionError("must not make a request"))
    monkeypatch.setattr(quota_extension.aiohttp, "ClientSession", session_class)
    monkeypatch.setenv("EXAMPLE_QUOTA_BASE_URL", base_url)
    _assert_error(await quota_extension.fetch(), error)
    session_class.assert_not_called()


@pytest.mark.parametrize("used", [0, 10])
async def test_fetch_and_registered_callback_read_real_fixture(
    fake_provider, start_server, monkeypatch, used
):
    state = fake_provider.QuotaState(limit=10, used=used)
    server = start_server(quota=state)
    monkeypatch.setenv("EXAMPLE_QUOTA_BASE_URL", _base_url(server) + "/")
    quota_extension.register()
    spec = provider_quotas.quota_fetcher("example_quota")
    for results in (
        await quota_extension.fetch(),
        await spec.fetch(None, None),
        await provider_quotas.gather_all(),
    ):
        assert len(results) == 1
        card = results[0]
        assert (card.name, card.display_name) == ("example_quota", "Example Quota")
        assert card.ok is True and card.error is None
        assert card.key_configured is False
        assert card.key_masked == "Local simulation (no credentials)"
        assert card.key_ref is None and card.key_index is None
        assert len(card.usages) == 1
        usage = card.usages[0]
        assert (usage.label, usage.unit, usage.used, usage.limit) == (
            "Daily requests",
            "requests",
            used,
            10,
        )
        assert usage.reset_at.isoformat() == state.snapshot()["reset_at"]
        assert usage.reset_at.utcoffset() == timedelta(0)
        assert card.fetched_at.utcoffset() == timedelta(0)
    assert state.snapshot()["used"] == used


async def test_offset_timestamp_is_normalized_without_credentials(response_server):
    payload = _valid_payload()
    payload["reset_at"] = (
        datetime.fromisoformat(payload["reset_at"])
        .astimezone(timezone(timedelta(hours=8)))
        .isoformat()
    )
    _server, requests = response_server(
        json.dumps(payload).encode(), headers={"Set-Cookie": "simulation=ignored"}
    )
    for _ in range(2):
        result = (await quota_extension.fetch(object(), object()))[0]
        assert result.ok
        assert result.usages[0].reset_at.utcoffset() == timedelta(0)
    assert len(requests) == 2
    for path, headers in requests:
        assert path == "/usage"
        assert "Authorization" not in headers and "Cookie" not in headers


@pytest.mark.parametrize(
    "field,value",
    [
        ("used", -1),
        ("limit", 0),
        ("used", 11),
        ("used", True),
        ("used", None),
        ("used", "2"),
        ("used", 0.5),
        ("used", float("nan")),
        ("limit", 2**53),
        ("reset_at", None),
        ("reset_at", "sensitive-detail"),
        ("reset_at", "2099-01-01T00:00:00"),
        ("reset_at", "2000-01-01T00:00:00Z"),
        ("reset_at", "9999-12-31T00:00:00Z"),
    ],
)
async def test_invalid_usage_never_becomes_a_snapshot(response_server, field, value):
    payload = {**_valid_payload(), field: value}
    response_server(json.dumps(payload).encode())
    _assert_error(await quota_extension.fetch(), "parse_error")


@pytest.mark.parametrize("missing", ["used", "reset_at"])
async def test_missing_fields_are_errors(response_server, missing):
    payload = _valid_payload()
    del payload[missing]
    response_server(json.dumps(payload).encode())
    _assert_error(await quota_extension.fetch(), "parse_error")


@pytest.mark.parametrize("body", [b"null", b'"sensitive-detail"', b'{"secret":'])
async def test_invalid_json_or_shape_is_an_error(response_server, body):
    response_server(body)
    _assert_error(await quota_extension.fetch(), "parse_error")


async def test_wrong_content_type_is_an_error(response_server):
    response_server(json.dumps(_valid_payload()).encode(), content_type="text/html")
    _assert_error(await quota_extension.fetch(), "parse_error")


@pytest.mark.parametrize("status", [401, 403, 429, 500])
async def test_http_errors_are_sanitized(response_server, status):
    response_server(b"sensitive-detail-must-not-escape", status=status)
    _assert_error(
        await quota_extension.fetch(), "auth_failed" if status in {401, 403} else f"http_{status}"
    )


async def test_redirects_are_not_followed(response_server):
    target, requests = response_server(json.dumps(_valid_payload()).encode())
    response_server(b"", status=302, headers={"Location": f"{_base_url(target)}/usage"})
    _assert_error(await quota_extension.fetch(), "http_302")
    assert requests == []


async def test_timeout_is_bounded_and_structured(response_server, monkeypatch):
    response_server(json.dumps(_valid_payload()).encode(), delay=0.2)
    monkeypatch.setattr(quota_extension, "_TIMEOUT_SECONDS", 0.02)
    _assert_error(await asyncio.wait_for(quota_extension.fetch(), timeout=1), "timeout")


async def test_disconnected_fixture_is_not_zero_quota(fake_provider, start_server, monkeypatch):
    class DisconnectedHandler(fake_provider.FakeHandler):
        def do_GET(self):
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)

    server = start_server(DisconnectedHandler)
    monkeypatch.setenv("EXAMPLE_QUOTA_BASE_URL", _base_url(server))
    _assert_error(await quota_extension.fetch(), "unreachable")
