"""Unit tests for RequestLogMiddleware log-level routing."""

from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI, Response
from httpx import ASGITransport, AsyncClient

from serving.observability.alert_rules import _is_failed_request
from serving.servers.middleware.request_id import RequestIdMiddleware
from serving.servers.middleware.request_log import RequestLogMiddleware
from serving.utils import context as req_ctx

_LOGGER_NAME = "serving.servers.middleware.request_log"


@pytest.fixture(autouse=True)
def _reset_logging_state():
    """Ensure the target logger and root logger are in a clean state.

    Other test modules (e.g., server integration tests) may trigger
    ``setup_logging()`` which installs a JsonFormatter and changes the
    root logger level.  This fixture resets both so caplog works
    correctly regardless of test ordering.
    """
    target = logging.getLogger(_LOGGER_NAME)
    root = logging.getLogger()

    saved_root_level = root.level
    saved_root_handlers = root.handlers[:]
    saved_target_level = target.level
    saved_target_propagate = target.propagate

    # Reset root to default state so caplog captures behave predictably
    root.setLevel(logging.WARNING)
    for h in root.handlers:
        h.setFormatter(logging.Formatter())

    yield

    # Restore
    root.setLevel(saved_root_level)
    root.handlers = saved_root_handlers
    target.setLevel(saved_target_level)
    target.propagate = saved_target_propagate


@pytest.fixture
def app_with_middleware():
    """Minimal FastAPI app with only RequestLogMiddleware installed."""
    app = FastAPI()
    app.add_middleware(RequestLogMiddleware)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/health/deep")
    def health_deep():
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics():
        return {}

    @app.get("/v1/chat/completions")
    def completions():
        return {}

    @app.get("/user/me")
    def unauthorized():
        return Response(status_code=401)

    # ``async def`` on purpose: it mirrors the real completions handler and keeps
    # the contextvar in the request's own context. A sync endpoint runs in a
    # threadpool with a *copied* context, so nothing it writes to req_ctx would
    # reach this middleware.
    @app.get("/v1/chat/completions-upstream-401")
    async def upstream_unauthorized():
        # What the completions error path does once it has resolved the failing
        # upstream: publish the attribution durably into req_ctx (the
        # ``req_ctx.push`` scope around the adapter call is already unwound), so
        # the middleware can tell a relayed upstream 401 from one the gateway
        # issued itself.
        req_ctx.update({"provider": "diffusiongemma"})
        return Response(status_code=401)

    # ``async def`` for the same contextvar reason as above. Mirrors what the
    # inference handlers publish once they have judged the caller's X-Probe
    # marker trustworthy.
    @app.get("/v1/chat/completions-trusted-probe")
    async def trusted_probe():
        req_ctx.update({"synthetic_probe": True})
        return {}

    return app


@pytest.fixture
def app_with_id_and_log_middleware():
    """App with the real middleware pair, in the order ``app.py`` installs them.

    ``add_middleware`` prepends, so ``RequestIdMiddleware`` added last is the
    outermost and seeds the request context before ``RequestLogMiddleware`` runs.
    Needed to exercise anything about state carried *between* requests.
    """
    app = FastAPI()

    @app.get("/v1/chat/completions-upstream-500")
    async def upstream_error():
        req_ctx.publish_upstream_provider("diffusiongemma")
        return Response(status_code=500)

    @app.get("/user/me")
    async def gateway_unauthorized():
        return Response(status_code=401)

    app.add_middleware(RequestLogMiddleware)
    app.add_middleware(RequestIdMiddleware)
    return app


async def _get(app, path: str, headers: dict[str, str] | None = None) -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await client.get(path, headers=headers)


def _window_item(record: logging.LogRecord) -> dict:
    """Project a request-log record exactly as ``FailedRequestRateRule`` does.

    Lets a middleware test assert the downstream alerting verdict from the real
    record instead of a hand-built dict, so the two stay in step.
    """
    return {
        "status": int(record.status_code),
        "provider": getattr(record, "provider", None),
        "path": getattr(record, "path", None),
        "client_error_kind": getattr(record, "client_error_kind", None),
    }


class TestRequestLogMiddleware:
    """Verify verbose paths log at DEBUG and normal paths log at INFO."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/health", "/health/deep", "/metrics"])
    async def test_verbose_paths_log_at_debug(self, app_with_middleware, caplog, path):
        """Quiet health and metrics paths are still visible at DEBUG."""
        with caplog.at_level(logging.DEBUG, logger="serving.servers.middleware.request_log"):
            await _get(app_with_middleware, path)

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert records, f"Expected an http_request log record for {path}"
        assert all(r.levelno == logging.DEBUG for r in records)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/health", "/health/deep", "/metrics"])
    async def test_verbose_paths_silent_at_info(self, app_with_middleware, caplog, path):
        """Quiet health and metrics paths do not emit INFO request logs."""
        with caplog.at_level(logging.INFO, logger="serving.servers.middleware.request_log"):
            await _get(app_with_middleware, path)

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert not records, f"Expected no http_request log at INFO level for {path}"

    @pytest.mark.asyncio
    async def test_trusted_probe_verdict_from_ctx_demotes_to_debug(
        self, app_with_middleware, caplog
    ):
        """A handler-published trusted-probe verdict demotes the request line."""
        with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
            await _get(app_with_middleware, "/v1/chat/completions-trusted-probe")

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert records
        assert all(r.levelno == logging.DEBUG for r in records)

    @pytest.mark.asyncio
    async def test_bare_probe_header_no_longer_demotes(self, app_with_middleware, caplog):
        """The raw X-Probe header alone must not demote the request line.

        The middleware reads the handler's trusted-probe verdict from req_ctx;
        a request whose handler published nothing (here: a plain endpoint)
        logs at INFO even with the header set — otherwise any scanner could
        keep its traffic out of the INFO log with one header.
        """
        with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
            await _get(
                app_with_middleware,
                "/v1/chat/completions",
                headers={"X-Probe": "synthetic"},
            )

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert records, "Expected the probe-headered request to log at INFO"
        assert all(r.levelno == logging.INFO for r in records)

    @pytest.mark.asyncio
    async def test_request_log_includes_client_and_peer_ip(
        self, app_with_middleware, caplog, monkeypatch
    ):
        """Request logs carry both trusted client IP and socket peer IP."""
        monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
        monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1/32")

        with caplog.at_level(logging.INFO, logger="serving.servers.middleware.request_log"):
            await _get(
                app_with_middleware,
                "/v1/chat/completions",
                headers={
                    "x-forwarded-for": "8.8.8.8",
                    "x-real-ip": "8.8.8.8",
                    "user-agent": "pytest-client",
                    "origin": "https://gateway.example.com",
                },
            )

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert records
        record = records[-1]
        assert record.remote_ip == "8.8.8.8"
        assert record.peer_ip
        assert record.ip_source == "x-forwarded-for"
        assert record.ip_resolved is True
        assert record.trusted_forwarded_headers is True
        assert record.x_forwarded_for == "8.8.8.8"
        assert record.x_real_ip == "8.8.8.8"
        assert record.user_agent == "pytest-client"
        assert record.origin == "https://gateway.example.com"

    @pytest.mark.asyncio
    async def test_request_log_json_output_carries_cf_connecting_ip(
        self, app_with_middleware, caplog, monkeypatch
    ):
        """The Cloudflare header survives JSON serialization, not just the record.

        Both formatters emit only keys in ``_STRUCTURED_LOG_KEYS``, so a field
        set on the record is still dropped from production logs unless it is
        whitelisted there.
        """
        import json

        from serving.utils.logging import JsonFormatter

        monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
        monkeypatch.setenv("TRUST_CLOUDFLARE_HEADERS", "1")
        monkeypatch.setenv("TRUSTED_CLOUDFLARE_NETWORKS", "127.0.0.1/32")

        with caplog.at_level(logging.INFO, logger="serving.servers.middleware.request_log"):
            await _get(
                app_with_middleware,
                "/v1/chat/completions",
                headers={
                    "cf-connecting-ip": "2606:4700:4700::1111",
                    "x-forwarded-for": "1.2.3.4, 2606:4700:4700::1111",
                },
            )

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert records
        record = records[-1]
        assert record.remote_ip == "2606:4700:4700::1111"
        assert record.ip_source == "cf-connecting-ip"

        payload = json.loads(JsonFormatter().format(record))
        assert payload["cf_connecting_ip"] == "2606:4700:4700::1111"
        assert payload["remote_ip"] == "2606:4700:4700::1111"
        assert payload["ip_source"] == "cf-connecting-ip"
        assert payload["ip_resolved"] is True
        assert payload["trusted_cloudflare_headers"] is True
        # The spoofable header is retained so an attempt stays visible.
        assert payload["x_forwarded_for"] == "1.2.3.4, 2606:4700:4700::1111"

    def test_unresolved_provenance_warning_survives_json_formatting(self, caplog):
        """The resolver's warning retains its outcome and source in JSON logs.

        From an untrusted, non-routable peer: a loopback one with no forwarding
        header is the host's own call, which logs at DEBUG instead.
        """
        import json

        from starlette.requests import Request

        from serving.utils.logging import JsonFormatter
        from serving.utils.request_ip import get_client_ip_info

        with caplog.at_level(logging.WARNING, logger="serving.utils.request_ip"):
            get_client_ip_info(
                Request(
                    {
                        "type": "http",
                        "method": "GET",
                        "path": "/",
                        "headers": [],
                        "client": ("203.0.113.9", 12345),
                    }
                )
            )

        records = [
            record
            for record in caplog.records
            if record.getMessage() == "client_ip_resolution_unresolved"
        ]
        assert records
        record = records[-1]
        payload = json.loads(JsonFormatter().format(record))
        assert payload["event"] == "client_ip_resolution"
        assert payload["result"] == "unresolved"
        assert payload["source"] == record.source
        assert payload["peer_ip"] == record.peer_ip

    @pytest.mark.asyncio
    async def test_unauthorized_path_is_silent_at_info(self, app_with_middleware, caplog):
        """401 auth challenges do not emit INFO request logs."""
        with caplog.at_level(logging.INFO, logger="serving.servers.middleware.request_log"):
            await _get(app_with_middleware, "/user/me")

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert not records, "Expected no INFO http_request log for 401 auth challenge"

    @pytest.mark.asyncio
    async def test_unauthorized_path_logs_at_debug(self, app_with_middleware, caplog):
        """401 auth challenges remain available at DEBUG."""
        with caplog.at_level(logging.DEBUG, logger="serving.servers.middleware.request_log"):
            await _get(app_with_middleware, "/user/me")

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert records, "Expected a DEBUG http_request log for 401 auth challenge"
        assert all(r.levelno == logging.DEBUG for r in records)

    @pytest.mark.asyncio
    async def test_upstream_attributed_401_logs_at_info(self, app_with_middleware, caplog):
        """A relayed upstream 401 is an outage, not token-refresh churn.

        Regression for the hour-long ``diffusiongemma`` outage: a local proxy
        rejected the gateway's own key on every request, and the propagated 401
        was filed in the auth-challenge bucket and logged at DEBUG — below the
        default INFO threshold, so the request log showed nothing at all.
        """
        with caplog.at_level(logging.INFO, logger="serving.servers.middleware.request_log"):
            await _get(app_with_middleware, "/v1/chat/completions-upstream-401")

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert records, "Expected an INFO http_request log for an upstream 401"
        record = records[-1]
        assert record.levelno == logging.INFO
        assert record.status_code == 401
        # The provider label is what makes the outage attributable in the log.
        assert record.provider == "diffusiongemma"

    @pytest.mark.asyncio
    async def test_gateway_401_without_provider_stays_demoted(self, app_with_middleware, caplog):
        """The demotion still applies to the gateway's own challenges only."""
        with caplog.at_level(logging.DEBUG, logger="serving.servers.middleware.request_log"):
            await _get(app_with_middleware, "/user/me")

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert records
        record = records[-1]
        assert record.levelno == logging.DEBUG
        assert record.status_code == 401
        assert record.provider is None

    @pytest.mark.asyncio
    async def test_gateway_401_after_upstream_failure_is_not_an_upstream_failure(
        self, app_with_id_and_log_middleware, caplog
    ):
        """The upstream label must not survive into the next request in the task.

        ``publish_upstream_provider`` writes durably (the ``req_ctx.push`` scope
        is unwound by the time the error handler runs), and an ASGI server or test
        transport drives sequential scopes from one task. Without a per-request
        reset, the next gateway-issued 401 inherits the previous request's
        provider — so ordinary client-auth churn is logged as an upstream failure
        and counted by ``FailedRequestRateRule``, which is both a false alarm and
        a way to keep the rule permanently breached.
        """
        with caplog.at_level(logging.DEBUG, logger="serving.servers.middleware.request_log"):
            await _get(app_with_id_and_log_middleware, "/v1/chat/completions-upstream-500")
            await _get(app_with_id_and_log_middleware, "/user/me")

        records = [r for r in caplog.records if r.getMessage() == "http_request"]
        assert len(records) == 2

        # The upstream failure itself is still attributed and still loud.
        upstream = records[0]
        assert upstream.status_code == 500
        assert upstream.provider == "diffusiongemma"

        # The gateway's own challenge that follows it is not.
        challenge = records[1]
        assert challenge.status_code == 401
        assert challenge.provider is None, "stale upstream label leaked into the next request"
        assert challenge.levelno == logging.DEBUG

        # ...and the failed-request rule agrees, reading the same record fields.
        assert _is_failed_request(_window_item(upstream)) is True
        assert _is_failed_request(_window_item(challenge)) is False


# --- failures, non-HTTP scopes and the debug header dump -----------------------


def _http_scope(headers: list[tuple[bytes, bytes]] | None = None) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "headers": headers or [(b"host", b"gateway.test")],
        "client": ("203.0.113.9", 4242),
        "server": ("gateway.test", 80),
    }


async def _receive() -> dict:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _discard(_message: dict) -> None:
    return None


class _StatusError(Exception):
    status_code = 418


class UpstreamTimeoutError(Exception):
    """Named like the timeout errors the adapters raise."""


@pytest.mark.parametrize(
    ("raised", "status"),
    [
        (_StatusError("teapot"), 418),
        (UpstreamTimeoutError("upstream took too long"), 504),
        (RuntimeError("boom"), 500),
    ],
    ids=["own-status", "timeout", "other"],
)
async def test_a_failing_request_is_logged_as_an_error_and_still_raised(caplog, raised, status):
    async def failing_app(scope, receive, send):
        raise raised

    middleware = RequestLogMiddleware(failing_app)

    with caplog.at_level(logging.INFO, logger=_LOGGER_NAME), pytest.raises(type(raised)):
        await middleware(_http_scope(), _receive, _discard)

    [record] = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert record.levelno == logging.ERROR
    assert (record.status_code, record.error_type) == (status, type(raised).__name__)
    assert record.error == str(raised)


def _answering(status: int):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    return app


def _ingest_scope() -> dict:
    scope = _http_scope([(b"host", b"gateway.test"), (b"user-agent", b"openinfra-reporter")])
    scope["path"] = "/internal/openinfra/ingest"
    scope["raw_path"] = scope["path"].encode()
    return scope


@pytest.mark.parametrize(
    ("status", "level"),
    [(200, logging.DEBUG), (400, logging.INFO), (413, logging.INFO), (503, logging.INFO)],
)
async def test_an_openinfra_snapshot_is_logged_at_info_only_when_refused(caplog, status, level):
    """Reporters post a snapshot every second from every GPU host.

    A stored one is DEBUG, as uvicorn's access log leaves it out; it was most
    of the INFO log. A refused one keeps its level.
    """
    with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
        await RequestLogMiddleware(_answering(status))(_ingest_scope(), _receive, _discard)

    [record] = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert (record.status_code, record.levelno) == (status, level)


async def test_an_openinfra_snapshot_that_fails_is_still_an_error(caplog):
    async def failing_app(scope, receive, send):
        raise RuntimeError("boom")

    with caplog.at_level(logging.INFO, logger=_LOGGER_NAME), pytest.raises(RuntimeError):
        await RequestLogMiddleware(failing_app)(_ingest_scope(), _receive, _discard)

    [record] = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert (record.status_code, record.levelno) == (500, logging.ERROR)


async def test_a_non_http_scope_passes_through_unlogged(caplog):
    seen: list[str] = []

    async def lifespan_app(scope, receive, send):
        seen.append(scope["type"])

    with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
        await RequestLogMiddleware(lifespan_app)({"type": "lifespan"}, _receive, _discard)

    assert seen == ["lifespan"]
    assert not [r for r in caplog.records if r.name == _LOGGER_NAME]


async def test_the_debug_header_dump_never_contains_a_credential(caplog):
    secret = "sk-live-must-not-be-logged-0123456789"

    async def ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    headers = [
        (b"host", b"gateway.test"),
        (b"authorization", f"Bearer {secret}".encode()),
        (b"x-api-key", secret.encode()),
        (b"x-long", b"y" * 600),
    ]
    with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
        await RequestLogMiddleware(ok_app)(_http_scope(headers), _receive, _discard)

    [dump] = [r for r in caplog.records if r.getMessage() == "http_request_headers"]
    assert dump.headers["authorization"] == "***"
    assert dump.headers["x-api-key"] == "***"
    assert dump.headers["x-long"] == "y" * 256 + "…"
    assert secret not in repr([r.__dict__ for r in caplog.records])


# --- what a client chooses is cut and escaped ---------------------------------
#
# The line is written for every request, an anonymous 404 included, and the
# client chooses its headers and path, up to the server's 16 KiB header limit:
# the formatter's JSON escaping turned 15 KB of them into a 60-105 KB line.


def _hostile_scope() -> dict:
    high = "\xe9".encode("latin-1") * 4000
    scope = _http_scope(
        [
            (b"host", b"h" * 2000),
            (b"user-agent", high),
            (b"referer", b"https://evil.test/" + high),
            (b"origin", high),
            (b"x-forwarded-for", b"203.0.113.1, " * 300),
            (b"x-real-ip", high),
            (b"x-session-id", b"s" * 3000),
        ]
    )
    scope["path"] = "/v1/" + "a" * 3000
    scope["raw_path"] = scope["path"].encode()
    return scope


async def _ok(scope, receive, send):
    await send({"type": "http.response.start", "status": 404, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


async def test_a_request_line_keeps_a_bounded_part_of_each_value(caplog):
    from serving.servers.middleware.request_log import (
        MAX_LOGGED_PATH_CHARS,
        MAX_LOGGED_VALUE_CHARS,
    )
    from serving.utils.logging import JsonFormatter, PlainFormatter

    with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
        await RequestLogMiddleware(_ok)(_hostile_scope(), _receive, _discard)

    [record] = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert len(record.path) == MAX_LOGGED_PATH_CHARS + 1
    for field in ("host", "user_agent", "referer", "origin", "x_forwarded_for", "session_id"):
        value = getattr(record, field)
        assert len(value) == MAX_LOGGED_VALUE_CHARS + 1, field
        assert value.endswith("…")
    plain = PlainFormatter(fmt="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    # About 40 KB of headers and path; the line keeps a few KB of them.
    assert len(plain.format(record)) < 16_000
    assert len(JsonFormatter().format(record)) < 8_000


async def test_control_characters_in_a_value_are_escaped(caplog):
    scope = _http_scope(
        [
            (b"host", b"gateway.test"),
            (b"user-agent", b"agent\r\nlevel=ERROR forged=1"),
            (b"referer", "https://x.test/‮".encode()),
        ]
    )
    scope["path"] = "/v1/x\x1b[31mred\u2028"

    with caplog.at_level(logging.INFO, logger=_LOGGER_NAME):
        await RequestLogMiddleware(_ok)(scope, _receive, _discard)

    [record] = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert record.user_agent == "agent\\r\\nlevel=ERROR forged=1"
    assert record.path == "/v1/x\\x1b[31mred\\u2028"
    # The referer arrived as latin-1 text: its UTF-8 bytes include C1 controls.
    assert "\\x80" in record.referer or "\\x8e" in record.referer
    assert all(ch.isprintable() for ch in record.user_agent + record.path + record.referer)


# --- addresses and credentials ------------------------------------------------
#
# A browser sends the full address of the page a request came from: the page
# that resets a password carries its live token in the query, and it calls
# /auth/accounts on load, so the token reached the INFO log through Referer.


async def test_a_referer_is_logged_without_its_query(caplog):
    token = "Zt9vQ2liveResetToken_from_email"
    scope = _http_scope(
        [
            (b"host", b"gateway.test"),
            (
                b"referer",
                f"https://user:pw@freeinference.org/reset-password?token={token}#x".encode(),
            ),
            (b"origin", b"https://freeinference.org/also?token=" + token.encode()),
        ]
    )

    with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
        await RequestLogMiddleware(_ok)(scope, _receive, _discard)

    [record] = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert record.referer == "https://freeinference.org/reset-password"
    assert record.origin == "https://freeinference.org/also"
    [dump] = [r for r in caplog.records if r.getMessage() == "http_request_headers"]
    assert dump.headers["referer"] == "https://freeinference.org/reset-password"
    logged = repr([r.__dict__ for r in caplog.records])
    assert token not in logged
    assert "pw@" not in logged


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://freeinference.org", "https://freeinference.org"),
        ("https://freeinference.org:8443/a/b?c=d", "https://freeinference.org:8443/a/b"),
        ("null", "null"),
        ("/relative/path?q=1#f", "/relative/path"),
        ("http://[::1/broken?token=t", "http://[::1/broken"),
    ],
)
def test_what_an_address_keeps(value, expected):
    from serving.servers.middleware.request_log import loggable_url

    assert loggable_url(value) == expected


async def test_the_debug_header_dump_masks_every_credential_header(caplog):
    secret = "sk-live-must-not-be-logged-0123456789"
    names = [
        b"cookie",
        b"api-key",
        b"x-on-behalf-of",
        b"x-on-behalf-of-assertion",
        b"proxy-authorization",
        b"x-goog-api-key",
        b"x-custom-token",
        b"x-client-secret",
    ]
    headers = [(b"host", b"gateway.test"), (b"accept", b"application/json")]
    headers += [(name, secret.encode()) for name in names]

    with caplog.at_level(logging.DEBUG, logger=_LOGGER_NAME):
        await RequestLogMiddleware(_ok)(_http_scope(headers), _receive, _discard)

    [dump] = [r for r in caplog.records if r.getMessage() == "http_request_headers"]
    for name in names:
        assert dump.headers[name.decode()] == "***", name
    assert dump.headers["accept"] == "application/json"
    assert secret not in repr([r.__dict__ for r in caplog.records])
