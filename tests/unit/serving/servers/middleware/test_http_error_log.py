"""The ``http_error`` line: its logger, and its level by status and by who refused."""

from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from serving.servers.middleware.error import install_error_handlers, log_http_error
from serving.servers.routers import anthropic_messages
from serving.utils import context as req_ctx

_LOGGER = "serving.servers.errors"


def _request(path: str = "/v1/chat/completions") -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
        }
    )


def _http_errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "http_error"]


@pytest.mark.parametrize("status", [401, 403, 404, 429])
def test_a_routine_refusal_the_gateway_issued_is_debug(caplog, status):
    """A challenge, a refused role, an unknown path, a rate limit or a lockout."""
    with (
        caplog.at_level(logging.DEBUG, logger=_LOGGER),
        req_ctx.push(**{req_ctx.PROVIDER: None}),
    ):
        log_http_error(_request(), HTTPException(status, "refused"), "invalid_request_error")

    [record] = _http_errors(caplog)
    assert (record.name, record.levelno, record.status_code) == (_LOGGER, logging.DEBUG, status)
    assert record.detail == "refused"


@pytest.mark.parametrize("status", [401, 404, 429])
def test_the_same_status_relayed_from_an_upstream_is_a_warning(caplog, status):
    """An upstream's refusal names a provider: a fault of the gateway's own setup."""
    with (
        caplog.at_level(logging.DEBUG, logger=_LOGGER),
        req_ctx.push(**{req_ctx.PROVIDER: "upstream-a"}),
    ):
        log_http_error(_request(), HTTPException(status, "refused"), "invalid_request_error")

    [record] = _http_errors(caplog)
    assert record.levelno == logging.WARNING


@pytest.mark.parametrize(
    ("status", "level"),
    [(400, logging.WARNING), (405, logging.WARNING), (500, logging.ERROR), (503, logging.ERROR)],
)
def test_other_client_errors_warn_and_server_errors_are_errors(caplog, status, level):
    with (
        caplog.at_level(logging.DEBUG, logger=_LOGGER),
        req_ctx.push(**{req_ctx.PROVIDER: None}),
    ):
        log_http_error(_request(), HTTPException(status, "failed"), "server_error")

    [record] = _http_errors(caplog)
    assert record.levelno == level
    # A server error keeps its traceback; a client error has none to give.
    assert (record.exc_info is not None) == (status >= 500)


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/chat/completions", "/auth/refresh"])
async def test_the_live_handler_logs_under_the_neutral_logger(caplog, path):
    """The app-wide handler lives in the Anthropic router but answers every path."""
    with caplog.at_level(logging.DEBUG):
        await anthropic_messages.anthropic_aware_http_exception_handler(
            _request(path), HTTPException(400, "Missing required field: model")
        )

    [record] = _http_errors(caplog)
    assert (record.name, record.levelno, record.path) == (_LOGGER, logging.WARNING, path)


def test_the_fallback_handler_logs_the_same_line(caplog):
    """``install_error_handlers``' handler, shadowed in the app, serves test apps."""
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/refused")
    def refused() -> None:
        raise HTTPException(403, "Admin access required.")

    with caplog.at_level(logging.DEBUG, logger=_LOGGER), TestClient(app) as client:
        assert client.get("/refused").status_code == 403

    [record] = _http_errors(caplog)
    assert (record.name, record.levelno, record.status_code) == (_LOGGER, logging.DEBUG, 403)
