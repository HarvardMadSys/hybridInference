"""Unit tests for /v1/embeddings request logging.

Verifies the embeddings endpoint logs to the shared ``api_logs`` store
(tagged ``request_type=embedding``) on both success and error paths, mirroring
the chat/completions logging contract that the dashboards read from.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import aiohttp
import pytest

from serving.observability.alert_rules import _is_failed_request
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter
from serving.servers.middleware.request_id import RequestIdMiddleware
from serving.servers.middleware.request_log import RequestLogMiddleware
from serving.servers.routers import embeddings
from serving.utils.errors import TRUNCATED_SUFFIX
from tests.fixtures.embeddings_app import (
    _PAID_PRICING,
    _build_app,
    _CapturingLogger,
    _CapturingOpStore,
    _FakeAdapter,
    _ok_response,
    _post,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

_FREE_PRICING = {"prompt": "0", "completion": "0"}
_REQUEST_LOG_LOGGER = "serving.servers.middleware.request_log"


@pytest.mark.asyncio
async def test_unknown_fallback_source_price_stops_embedding_before_primary_usage(monkeypatch):
    from serving.utils import context as req_ctx

    primary, fallback = _FakeAdapter(), _FakeAdapter()
    fallback.config.pricing_source = {"provider": "deepseek", "model": "deepseek-flash"}
    primary_dispatch, fallback_dispatch = AsyncMock(), AsyncMock()
    monkeypatch.setattr(primary, "embeddings", primary_dispatch)
    monkeypatch.setattr(fallback, "embeddings", fallback_dispatch)
    logger = _CapturingLogger()
    app = _build_app(FallbackEmbeddingAdapter([primary, fallback]), logger)
    with req_ctx.push(pricing_snapshot=None):
        response = await _post(app, {"model": "emb-model", "input": "hello"})
    assert response.status_code == 503
    primary_dispatch.assert_not_called()
    fallback_dispatch.assert_not_called()
    assert logger.calls == []


@pytest.mark.asyncio
async def test_embeddings_success_is_logged():
    response = {
        "object": "list",
        "model": "emb-model",
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
        "usage": {"prompt_tokens": 5, "total_tokens": 5},
    }
    adapter = _FakeAdapter(response=response)
    logger = _CapturingLogger()
    app = _build_app(adapter, logger)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})
    assert resp.status_code == 200

    assert len(logger.calls) == 1
    request_id, log_data = logger.calls[0]
    assert request_id.startswith("emb_")
    assert log_data["model_id"] == "emb-model"
    assert log_data["provider"] == "fake-provider"
    assert log_data["status_code"] == 200
    assert log_data["usage"] == {"prompt_tokens": 5, "total_tokens": 5}
    assert log_data["metadata"]["request_type"] == "embedding"
    assert log_data["metadata"]["user_id"] == "user-emb"
    assert log_data["metadata"]["api_key_id"] == 9
    # Full vectors must not be persisted — only a compact summary.
    assert log_data["response"]["data_count"] == 1
    assert log_data["response"]["dimensions"] == 3
    assert "data" not in log_data["response"]  # raw vectors omitted


@pytest.mark.parametrize(
    "response",
    [
        None,
        ["unexpected", "shape"],
        "not-a-dict",
        {"data": "not-a-list"},
        {"data": ["not-a-dict-item"]},
        {},
    ],
)
def test_response_summary_is_defensive(response):
    """``_response_summary`` must never raise on unexpected response shapes.

    It runs on the success path, so a crash here would turn a successful
    embedding into a 500 for the client.
    """
    summary = embeddings._response_summary(response, "emb-model")
    # The invariant is "never raises"; dimensions can't be inferred from any of
    # these malformed shapes, so it must stay None.
    assert isinstance(summary["data_count"], int)
    assert summary["dimensions"] is None


@pytest.mark.asyncio
async def test_embeddings_unknown_model_is_logged():
    adapter = _FakeAdapter(response={})
    logger = _CapturingLogger()
    app = _build_app(adapter, logger)

    resp = await _post(app, {"model": "does-not-exist", "input": "hello"})
    assert resp.status_code == 404

    assert len(logger.calls) == 1
    _, log_data = logger.calls[0]
    assert log_data["status_code"] == 404
    assert log_data["metadata"]["request_type"] == "embedding"
    assert log_data["error"]


@pytest.mark.asyncio
async def test_embeddings_adapter_error_is_logged():
    adapter = _FakeAdapter(raises=RuntimeError("boom"))
    logger = _CapturingLogger()
    app = _build_app(adapter, logger)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})
    assert resp.status_code == 500

    assert len(logger.calls) == 1
    _, log_data = logger.calls[0]
    assert log_data["status_code"] == 500
    assert log_data["metadata"]["request_type"] == "embedding"
    assert "boom" in log_data["error"]


@pytest.mark.asyncio
async def test_paid_embedding_increments_quota_counter():
    """A paid embedding model must bump the daily quota cost counter."""
    adapter = _FakeAdapter(response=_ok_response(), pricing=_PAID_PRICING)
    op_store = _CapturingOpStore()
    app = _build_app(adapter, _CapturingLogger(), op_store)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})
    assert resp.status_code == 200

    assert len(op_store.increments) == 1
    user_id, cost = op_store.increments[0]
    assert user_id == "user-emb"
    assert op_store.key_ids == [9]
    # 1000 prompt tokens * $1.0 / 1M = $0.001
    assert cost == pytest.approx(0.001)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter_kwargs", "status"),
    [
        # A free (zero-priced) model must not touch the cost counter.
        pytest.param({"response": _ok_response(), "pricing": _FREE_PRICING}, 200, id="free-model"),
        # A failed embedding must not be billed against the quota.
        pytest.param({"raises": RuntimeError("boom"), "pricing": _PAID_PRICING}, 500, id="error"),
    ],
)
async def test_the_quota_counter_is_not_incremented(adapter_kwargs, status):
    adapter = _FakeAdapter(**adapter_kwargs)
    op_store = _CapturingOpStore()
    app = _build_app(adapter, _CapturingLogger(), op_store)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})
    assert resp.status_code == status
    assert op_store.increments == []


@pytest.mark.asyncio
async def test_malformed_response_logged_as_error_not_billable_200():
    """A malformed (but non-raising) upstream response must not be logged as a
    billable 200 nor increment the quota — the client receives a 500.
    """
    # Missing the required ``usage`` field → fails EmbeddingResponse validation.
    adapter = _FakeAdapter(
        response={"object": "list", "model": "emb-model", "data": []},
        pricing=_PAID_PRICING,
    )
    logger = _CapturingLogger()
    op_store = _CapturingOpStore()
    app = _build_app(adapter, logger, op_store)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})
    assert resp.status_code == 500

    # Logged exactly once, as a 500 — never a 200.
    assert len(logger.calls) == 1
    _, log_data = logger.calls[0]
    assert log_data["status_code"] == 500
    assert log_data["error"].startswith("ValidationError: ")
    assert "EmbeddingResponse" in log_data["error"]
    # And the paid quota counter is untouched.
    assert op_store.increments == []


@pytest.mark.asyncio
async def test_coercible_string_usage_logged_as_int():
    """Coercible upstream usage (e.g. ``"prompt_tokens": "1000"``) must be
    logged as validated ints so the integer-column insert can't fail while the
    quota increment silently succeeds.
    """
    adapter = _FakeAdapter(
        response={
            "object": "list",
            "model": "emb-model",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": "1000", "total_tokens": "1000"},
        },
        pricing=_PAID_PRICING,
    )
    logger = _CapturingLogger()
    op_store = _CapturingOpStore()
    app = _build_app(adapter, logger, op_store)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})
    assert resp.status_code == 200

    _, log_data = logger.calls[0]
    assert log_data["usage"]["prompt_tokens"] == 1000
    assert isinstance(log_data["usage"]["prompt_tokens"], int)
    # Billing still happens, on the coerced value: 1000 * $1.0 / 1M = $0.001.
    assert op_store.increments == [("user-emb", pytest.approx(0.001))]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_count", [-5, 2147483648])
async def test_out_of_range_usage_not_billable_200(bad_count):
    """Token counts outside the api_logs INTEGER range (negative or above
    INT4_MAX) must be rejected before recording success.
    """
    adapter = _FakeAdapter(
        response={
            "object": "list",
            "model": "emb-model",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": bad_count, "total_tokens": bad_count},
        },
        pricing=_PAID_PRICING,
    )
    logger = _CapturingLogger()
    op_store = _CapturingOpStore()
    app = _build_app(adapter, logger, op_store)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})
    assert resp.status_code == 500
    assert logger.calls[0][1]["status_code"] == 500
    assert op_store.increments == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
async def test_non_finite_embedding_not_billable_200(bad_value):
    """Non-finite floats (which Starlette can't serialize) must be rejected
    before recording a billable 200 / incrementing quota, not after.
    """
    adapter = _FakeAdapter(
        response={
            "object": "list",
            "model": "emb-model",
            "data": [{"object": "embedding", "index": 0, "embedding": [bad_value, 0.2]}],
            "usage": {"prompt_tokens": 1000, "total_tokens": 1000},
        },
        pricing=_PAID_PRICING,
    )
    logger = _CapturingLogger()
    op_store = _CapturingOpStore()
    app = _build_app(adapter, logger, op_store)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})
    assert resp.status_code == 500

    assert len(logger.calls) == 1
    _, log_data = logger.calls[0]
    assert log_data["status_code"] == 500
    assert op_store.increments == []


_OK_RESPONSE = {
    "object": "list",
    "model": "emb-model",
    "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
    "usage": {"prompt_tokens": 5, "total_tokens": 5},
}
_PROBE_HEADERS = {"x-probe": "synthetic"}


@pytest.mark.asyncio
async def test_synthetic_probe_not_logged_but_still_billed():
    """Probe traffic is suppressed from api_logs unless opted in, but billing
    is NOT skipped: the x-probe header is caller-controlled, so exempting it
    from quota would let any client bypass enforcement.
    """
    adapter = _FakeAdapter(response=_OK_RESPONSE, pricing=_PAID_PRICING)
    logger = _CapturingLogger()
    op_store = _CapturingOpStore()
    app = _build_app(adapter, logger, op_store, log_synthetic_probes=False)

    resp = await _post(app, {"model": "emb-model", "input": "hi"}, headers=_PROBE_HEADERS)
    assert resp.status_code == 200
    # Not logged...
    assert logger.calls == []
    # ...but still billed (5 prompt tokens * $1.0 / 1M).
    assert op_store.increments == [("user-emb", pytest.approx(5 * 1.0 / 1_000_000))]


@pytest.mark.asyncio
async def test_synthetic_probe_logged_when_enabled_and_billed():
    """When log_synthetic_probes is on, the probe is logged and tagged, and is
    billed like any other request.
    """
    adapter = _FakeAdapter(response=_OK_RESPONSE, pricing=_PAID_PRICING)
    logger = _CapturingLogger()
    op_store = _CapturingOpStore()
    app = _build_app(adapter, logger, op_store, log_synthetic_probes=True)

    resp = await _post(app, {"model": "emb-model", "input": "hi"}, headers=_PROBE_HEADERS)
    assert resp.status_code == 200

    assert len(logger.calls) == 1
    _, log_data = logger.calls[0]
    assert log_data["metadata"]["synthetic_probe"] is True
    assert op_store.increments == [("user-emb", pytest.approx(5 * 1.0 / 1_000_000))]


@pytest.mark.asyncio
async def test_synthetic_probe_unknown_model_not_logged_by_default():
    """A suppressed probe to an unknown model is a clean 404 with no log row."""
    adapter = _FakeAdapter(response=_OK_RESPONSE)
    logger = _CapturingLogger()
    app = _build_app(adapter, logger, log_synthetic_probes=False)

    resp = await _post(app, {"model": "nope", "input": "hi"}, headers=_PROBE_HEADERS)
    assert resp.status_code == 404
    assert logger.calls == []


@pytest.mark.asyncio
async def test_probe_marker_from_untrusted_caller_is_ignored():
    """A free-tier key sending X-Probe: synthetic gets no probe treatment: the
    request is logged untagged and billed, exactly like ordinary traffic —
    otherwise the caller-controlled header would be a self-service opt-out
    from the request log.
    """
    adapter = _FakeAdapter(response=_OK_RESPONSE, pricing=_PAID_PRICING)
    logger = _CapturingLogger()
    op_store = _CapturingOpStore()
    app = _build_app(adapter, logger, op_store, log_synthetic_probes=False, user_role="free")

    resp = await _post(app, {"model": "emb-model", "input": "hi"}, headers=_PROBE_HEADERS)
    assert resp.status_code == 200
    assert len(logger.calls) == 1
    assert "synthetic_probe" not in logger.calls[0][1]["metadata"]
    assert op_store.increments == [("user-emb", pytest.approx(5 * 1.0 / 1_000_000))]


@pytest.mark.asyncio
async def test_non_probe_request_still_logged():
    """A normal (non-probe) request is unaffected by the suppression logic."""
    adapter = _FakeAdapter(response=_OK_RESPONSE)
    logger = _CapturingLogger()
    app = _build_app(adapter, logger, log_synthetic_probes=False)

    resp = await _post(app, {"model": "emb-model", "input": "hi"})
    assert resp.status_code == 200
    assert len(logger.calls) == 1
    assert "synthetic_probe" not in logger.calls[0][1]["metadata"]


@pytest.mark.asyncio
async def test_embeddings_falls_back_and_logs_serving_provider():
    """When the primary embedding backend fails, the request is served by the
    fallback (e.g. the staging canary) and the log row is attributed to the
    backend that actually served — not the primary.
    """
    primary = _FakeAdapter(raises=RuntimeError("primary down"), pricing=_FREE_PRICING)
    primary.config.provider = "sglang"
    secondary = _FakeAdapter(response=_ok_response(), pricing=_FREE_PRICING)
    secondary.config.provider = "staging"
    wrapper = FallbackEmbeddingAdapter([primary, secondary])

    logger = _CapturingLogger()
    app = _build_app(wrapper, logger)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})
    assert resp.status_code == 200

    assert len(logger.calls) == 1
    _, log_data = logger.calls[0]
    assert log_data["status_code"] == 200
    # Attributed to the backend that actually served (the fallback), not primary.
    assert log_data["provider"] == "staging"


@pytest.mark.asyncio
async def test_embeddings_all_backends_fail_is_500():
    """When every backend in the fallback chain fails, the endpoint returns 500
    and logs the last error.
    """
    primary = _FakeAdapter(raises=RuntimeError("primary down"))
    primary.config.provider = "sglang"
    secondary = _FakeAdapter(raises=RuntimeError("staging down"))
    secondary.config.provider = "staging"
    wrapper = FallbackEmbeddingAdapter([primary, secondary])

    logger = _CapturingLogger()
    app = _build_app(wrapper, logger)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})
    assert resp.status_code == 500

    assert len(logger.calls) == 1
    _, log_data = logger.calls[0]
    assert log_data["status_code"] == 500
    # The last backend's error is what surfaces.
    assert "staging down" in log_data["error"]


# ---------------------------------------------------------------------------
# Upstream attribution on the error path
#
# The DB log row takes ``provider`` as a value, but RequestLogMiddleware and the
# in-process alert rules can only read it from req_ctx. /v1/embeddings relays the
# upstream status verbatim, so without a req_ctx publish an upstream 401 — the
# gateway's own credential refused by the embedding backend — reaches both
# consumers as a bare 401 and is filed as routine client auth churn. The local
# embedding proxy shares its API key with the chat proxies, so this is the same
# credential outage the chat path alerts on.
# ---------------------------------------------------------------------------


def _build_logging_app(adapter: Any, logger: _CapturingLogger) -> FastAPI:
    """``_build_app`` plus the real middleware pair, in the order ``app.py`` uses.

    ``add_middleware`` prepends, so ``RequestIdMiddleware`` added last is
    outermost and seeds the context before ``RequestLogMiddleware`` observes it.
    """
    app = _build_app(adapter, logger)
    app.add_middleware(RequestLogMiddleware)
    app.add_middleware(RequestIdMiddleware)
    return app


def _window_item(record: logging.LogRecord) -> dict[str, Any]:
    """Project a request-log record exactly as ``FailedRequestRateRule`` does."""
    return {
        "status": int(record.status_code),
        "provider": getattr(record, "provider", None),
        "path": getattr(record, "path", None),
        "client_error_kind": getattr(record, "client_error_kind", None),
    }


def _upstream_error(status: int) -> aiohttp.ClientResponseError:
    """An ``aiohttp`` status error shaped like one a real embedding call raises."""
    url = "http://127.0.0.1:8001/v1/embeddings"
    request_info = SimpleNamespace(real_url=url, method="POST", url=url, headers={})
    return aiohttp.ClientResponseError(
        request_info,  # type: ignore[arg-type]
        (),
        status=status,
        message="Unauthorized",
    )


@pytest.mark.asyncio
async def test_embeddings_upstream_401_is_attributed_logged_and_counted(caplog):
    """An upstream 401 on /v1/embeddings must be loud, attributed, and counted.

    Regression for the class of outage this alerting exists for: the local
    embedding proxy rejects the gateway's configured key on every request, the
    endpoint relays the 401, and — with no upstream attribution in req_ctx — the
    request log demotes it to DEBUG and the failed-request rule skips it, so a
    total embedding outage produces no signal at all.
    """
    adapter = _FakeAdapter(raises=_upstream_error(401))
    adapter.config.provider = "local-embed"
    log_stub = _CapturingLogger()
    app = _build_logging_app(adapter, log_stub)

    with caplog.at_level(logging.DEBUG, logger=_REQUEST_LOG_LOGGER):
        resp = await _post(app, {"model": "emb-model", "input": "hello"})

    # The client still sees the upstream status and the generic message, as
    # before: the key refused is the gateway's, not the caller's.
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Embedding service error"

    records = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert records, "expected an http_request record for the failed embedding"
    record = records[-1]

    # Attributed...
    assert record.provider == "local-embed"
    # ...logged at INFO rather than demoted into the auth-challenge bucket...
    assert record.levelno == logging.INFO
    assert record.status_code == 401
    # ...and counted by the failed-request rule, from the same record fields it
    # reads in production.
    assert _is_failed_request(_window_item(record)) is True

    # The DB log row keeps the status and provider it always had.
    assert len(log_stub.calls) == 1
    _, log_data = log_stub.calls[0]
    assert log_data["status_code"] == 401
    assert log_data["provider"] == "local-embed"


@pytest.mark.asyncio
async def test_embeddings_gateway_404_stays_unattributed(caplog):
    """A gateway-issued rejection must not gain a provider label.

    The consumers read a present ``provider`` as "an upstream answered us", so
    attributing a request that never reached one would both misattribute the
    failure and erode that distinction.
    """
    app = _build_logging_app(_FakeAdapter(response=_OK_RESPONSE), _CapturingLogger())

    with caplog.at_level(logging.DEBUG, logger=_REQUEST_LOG_LOGGER):
        resp = await _post(app, {"model": "does-not-exist", "input": "hello"})

    assert resp.status_code == 404
    records = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert records
    assert records[-1].provider is None


@pytest.mark.asyncio
async def test_embeddings_upstream_500_is_attributed(caplog):
    """The non-``ClientResponseError`` path is post-dispatch and attributable too.

    A 500 counts as a failure either way, so what the label buys here is naming
    the offending backend in the alert's provider breakdown instead of "n/a".
    """
    adapter = _FakeAdapter(raises=RuntimeError("boom"))
    adapter.config.provider = "local-embed"
    app = _build_logging_app(adapter, _CapturingLogger())

    with caplog.at_level(logging.DEBUG, logger=_REQUEST_LOG_LOGGER):
        resp = await _post(app, {"model": "emb-model", "input": "hello"})

    assert resp.status_code == 500
    records = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert records
    assert records[-1].provider == "local-embed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra_body", "headers", "source"),
    [
        # EmbeddingRequest ignores fields it does not declare, so the resolver
        # reads the raw body; without that this surface would honour only the
        # header sources while the other two honour both.
        pytest.param(
            {"metadata": {"session_id": "emb-run-1"}}, None, "metadata.session_id", id="body"
        ),
        pytest.param({}, {"X-Session-ID": "emb-run-1"}, "x-session-id", id="header"),
    ],
)
async def test_embeddings_records_a_declared_session(extra_body, headers, source):
    adapter = _FakeAdapter(
        response={
            "object": "list",
            "model": "emb-model",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1]}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        }
    )
    logger = _CapturingLogger()
    app = _build_app(adapter, logger)

    resp = await _post(app, {"model": "emb-model", "input": "hello", **extra_body}, headers=headers)
    assert resp.status_code == 200

    _request_id, log_data = logger.calls[0]
    assert log_data["metadata"]["session_id"] == "emb-run-1"
    assert log_data["metadata"]["session_id_source"] == source


@pytest.mark.asyncio
async def test_embeddings_model_queued_is_relayed_and_left_out_of_the_failure_rate(caplog):
    """An on-demand embedding model waiting for a node: a 503, not a failure.

    The caller gets the deployment's message; the request log carries the tag and
    the DB row the type name, so neither failed-request alert counts it.
    """
    from serving.exceptions import UpstreamModelQueued

    error = UpstreamModelQueued(
        SimpleNamespace(real_url="http://127.0.0.1:8010/v1/embeddings"),  # type: ignore[arg-type]
        (),
        status=503,
        message="Service Unavailable",
    )
    error.error_body = (
        '{"error": {"message": "emb-model is queued on the cluster, waiting for a GPU.",'
        ' "type": "model_queued", "code": "model_queued"}}'
    )
    adapter = _FakeAdapter(raises=error)
    adapter.config.provider = "cluster-ondemand"
    log_stub = _CapturingLogger()
    app = _build_logging_app(adapter, log_stub)

    with caplog.at_level(logging.DEBUG, logger=_REQUEST_LOG_LOGGER):
        resp = await _post(app, {"model": "emb-model", "input": "hello"})

    assert resp.status_code == 503
    assert "waiting for a GPU" in resp.text
    record = [r for r in caplog.records if r.getMessage() == "http_request"][-1]
    assert record.client_error_kind == "model_queued"
    assert _is_failed_request(_window_item(record)) is False
    _, log_data = log_stub.calls[0]
    assert log_data["status_code"] == 503
    assert log_data["error"].startswith("UpstreamModelQueued:")


# ---------------------------------------------------------------------------
# Input rejections and failures of a fallback chain (issue #2063)
# ---------------------------------------------------------------------------


def _upstream_answer(status: int, reason: str, body: str) -> aiohttp.ClientResponseError:
    """An upstream's error answer with its body, as ``serving.http`` raises one."""
    url = "http://emb.invalid/v1/embeddings"
    request_info = SimpleNamespace(real_url=url, method="POST", url=url, headers={})
    error = aiohttp.ClientResponseError(
        request_info,  # type: ignore[arg-type]
        (),
        status=status,
        message=reason,
    )
    error.error_body = body  # type: ignore[attr-defined]
    return error


def _route(provider: str, **kwargs: Any) -> _FakeAdapter:
    """A fake route with its own provider label and endpoint id."""
    adapter = _FakeAdapter(**kwargs)
    adapter.config.provider = provider
    adapter.config.endpoint_id = f"emb-model:{provider}"
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reason"), [(400, "Bad Request"), (422, "Unprocessable Entity")]
)
async def test_embeddings_input_rejection_is_answered_with_the_upstream_reason(
    monkeypatch, status, reason
):
    """A 400 or 422 from the primary is answered as is, not re-sent to the next route.

    Re-sent, it reached the fallback route for the same rejection at several
    times the latency, while the caller got "Embedding service error" and the
    log row kept only "400 Bad Request". The caller now gets the upstream's
    reason, scrubbed as a chat error is, and the log row the upstream's whole
    answer.
    """
    body = (
        '{"error": {"message": "Input is too long: 9000 tokens, the limit is 8192'
        ' (emb-a.internal:8000). See https://docs.example.com/limits",'
        ' "type": "invalid_request_error"}}'
    )
    primary = _route("primary", raises=_upstream_answer(status, reason, body))
    fallback = _route("fallback", response=_ok_response())
    fallback_dispatch = AsyncMock(return_value=_ok_response())
    monkeypatch.setattr(fallback, "embeddings", fallback_dispatch)
    logger = _CapturingLogger()
    app = _build_app(FallbackEmbeddingAdapter([primary, fallback]), logger)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})

    assert resp.status_code == status
    detail = resp.json()["detail"]
    assert detail.startswith("Input is too long: 9000 tokens, the limit is 8192")
    # Scrubbed as a chat error is: no URL and no host.
    for leaked in ("https://", "example.com", "emb-a", "internal", "8000"):
        assert leaked not in detail
    fallback_dispatch.assert_not_called()

    assert len(logger.calls) == 1
    _, log_data = logger.calls[0]
    assert log_data["status_code"] == status
    assert log_data["provider"] == "primary"
    assert log_data["metadata"]["endpoint_id"] == "emb-model:primary"
    # The upstream's reason, not only its status line.
    assert "upstream_body=" in log_data["error"]
    assert "Input is too long: 9000 tokens" in log_data["error"]


@pytest.mark.asyncio
async def test_embeddings_input_rejection_log_row_keeps_a_bounded_upstream_body():
    body = '{"error": {"message": "' + "x" * 10_000 + '"}}'
    primary = _route("primary", raises=_upstream_answer(400, "Bad Request", body))
    logger = _CapturingLogger()
    app = _build_app(primary, logger)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})

    assert resp.status_code == 400
    error = logger.calls[0][1]["error"]
    assert "upstream_body=" in error
    assert len(error) <= 4000
    assert error.endswith(TRUNCATED_SUFFIX)


@pytest.mark.asyncio
async def test_embeddings_a_key_refused_on_the_primary_falls_back_to_the_next_route():
    """A 401 refuses the gateway's own key for that route, not the request.

    The next route has a key of its own and serves the request, which is logged
    against it.
    """
    primary = _route(
        "primary", raises=_upstream_answer(401, "Unauthorized", '{"error": "invalid api key"}')
    )
    fallback = _route("fallback", response=_ok_response())
    logger = _CapturingLogger()
    app = _build_app(FallbackEmbeddingAdapter([primary, fallback]), logger)

    resp = await _post(app, {"model": "emb-model", "input": "hello"})

    assert resp.status_code == 200
    assert len(logger.calls) == 1
    _, log_data = logger.calls[0]
    assert log_data["status_code"] == 200
    assert log_data["provider"] == "fallback"
    assert log_data["metadata"]["endpoint_id"] == "emb-model:fallback"


@pytest.mark.asyncio
async def test_embeddings_all_routes_failing_is_attributed_to_the_last_route(caplog):
    """When every route fails, the request is logged against the route that failed last.

    Read from the primary's config, a 502 the fallback produced was logged
    against a primary that had answered 503.
    """
    primary = _route(
        "primary",
        raises=_upstream_answer(503, "Service Unavailable", '{"error": "engine overloaded"}'),
    )
    fallback = _route(
        "fallback",
        raises=_upstream_answer(502, "Bad Gateway", "<html>no healthy upstream</html>"),
    )
    log_stub = _CapturingLogger()
    app = _build_logging_app(FallbackEmbeddingAdapter([primary, fallback]), log_stub)

    with caplog.at_level(logging.DEBUG, logger=_REQUEST_LOG_LOGGER):
        resp = await _post(app, {"model": "emb-model", "input": "hello"})

    assert resp.status_code == 502
    # Not the request's fault: the generic message, not the proxy's page.
    assert resp.json()["detail"] == "Embedding service error"
    record = [r for r in caplog.records if r.getMessage() == "http_request"][-1]
    assert record.provider == "fallback"

    assert len(log_stub.calls) == 1
    _, log_data = log_stub.calls[0]
    assert log_data["status_code"] == 502
    assert log_data["provider"] == "fallback"
    assert log_data["metadata"]["endpoint_id"] == "emb-model:fallback"
    assert "no healthy upstream" in log_data["error"]
