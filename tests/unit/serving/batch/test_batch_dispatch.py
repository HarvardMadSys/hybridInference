"""dispatch_item: one batch item through the real chat-completions handler.

The handler, the router and the cost tracker are the real ones; only the
upstream adapter is a stand-in, so these tests see what a batch item actually
gets: the request the handler reads, the scope it runs in, the cost it is
charged and the log row it leaves.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import weakref
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from serving.batch.dispatch import BATCH_USER_AGENT, DispatchResult, dispatch_item
from serving.utils import context as req_ctx
from tests.fixtures.batch_dispatch import (
    MODEL,
    _body,
    _owner,
    _setup,
    _Upstream,
)
from tests.fixtures.cost_increments import written_costs

if TYPE_CHECKING:
    from fastapi import FastAPI

    from serving.servers.deps import AppServices

BATCH_ID = "batch_0123456789abcdef"


class _StatusError(Exception):
    """An upstream error carrying an HTTP status, as SDK errors do."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"upstream said {status_code}")
        self.status_code = status_code


async def _dispatch(app: FastAPI, services: AppServices, **overrides: Any) -> DispatchResult:
    kwargs: dict[str, Any] = {
        "app": app,
        "services": services,
        "user_ctx": _owner(),
        "body": _body(),
        "batch_id": BATCH_ID,
    }
    kwargs.update(overrides)
    return await dispatch_item(**kwargs)


async def _logged_row(services: AppServices) -> dict[str, Any]:
    """The api_logs row the handler scheduled (a background write)."""
    for _ in range(200):
        if services.log_store.log_request.await_count:
            return services.log_store.log_request.await_args.kwargs
        await asyncio.sleep(0.001)
    raise AssertionError("no request log row was written")


async def test_cost_and_request_id_are_captured_and_logged_against_the_batch():
    app, services = _setup(_Upstream())

    result = await _dispatch(app, services, user_ctx={**_owner(), "project_id": "proj_batch"})

    row = await _logged_row(services)
    # 100 prompt tokens at $1/M plus 50 completion tokens at $2/M.
    assert result.cost_usd == pytest.approx(0.0002)
    assert row["upstream_cost_usd"] is None
    assert result.request_id is not None
    assert result.request_id == row["request_id"]
    assert row["metadata"]["batch_job_id"] == BATCH_ID
    assert row["metadata"]["user_id"] == "owner-1"
    # Charged to the key that created the batch, as a live request with it is.
    assert row["metadata"]["api_key_id"] == 41
    assert row["metadata"]["project_id"] == "proj_batch"
    assert row["metadata"]["user_agent"] == BATCH_USER_AGENT
    assert row["status_code"] == 200
    for _ in range(100):
        if services.operational_store.increment_user_costs.await_count:
            break
        await asyncio.sleep(0.001)
    [cost] = written_costs(services.operational_store)
    assert (cost.user_id, cost.cost_usd, cost.api_key_id, cost.requests, cost.project_id) == (
        "owner-1",
        pytest.approx(0.0002),
        41,
        1,
        "proj_batch",
    )


async def test_owner_role_is_published_in_a_scope_of_its_own():
    upstream = _Upstream()
    app, services = _setup(upstream)
    req_ctx.set({req_ctx.USER_ROLE: "admin", "request_id": "worker", "affinity_key": "other"})

    await _dispatch(app, services, user_ctx=_owner(role="pro"))

    seen = upstream.calls[0]["ctx"]
    assert seen[req_ctx.USER_ROLE] == "pro"
    assert seen["client_user_agent"] == BATCH_USER_AGENT
    assert seen[req_ctx.PRICING_TIME] is not None
    assert seen["affinity_key"] == "owner-key-hash"
    assert seen["user_id"] == "owner-1"
    # Nothing leaked back into the caller's context.
    assert req_ctx.get() == {
        req_ctx.USER_ROLE: "admin",
        "request_id": "worker",
        "affinity_key": "other",
    }


async def test_item_has_no_client_address_and_resolving_it_logs_nothing(caplog):
    app, services = _setup(_Upstream())
    caplog.set_level(logging.DEBUG, logger="serving.utils.request_ip")

    await _dispatch(app, services, user_ctx=_owner(auth_key_hash=None))

    row = await _logged_row(services)
    assert row["metadata"]["ip"] == "unknown"
    assert not [r for r in caplog.records if r.getMessage() == "client_ip_resolution_unresolved"]


async def test_anonymous_item_gets_no_sticky_affinity():
    upstream = _Upstream()
    app, services = _setup(upstream)
    anonymous = {"user_id": "anonymous", "role": "admin", "authenticated": False, "is_admin": True}

    result = await _dispatch(app, services, user_ctx=anonymous)

    assert result.status_code == 200
    assert upstream.calls[0]["ctx"]["affinity_key"] is None


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"model": MODEL}, 400, "invalid_request"),
        (
            {"model": "no-such-model", "messages": [{"role": "user", "content": "x"}]},
            404,
            "model_not_found",
        ),
    ],
)
async def test_caller_errors_are_final(body, status, code):
    upstream = _Upstream()
    app, services = _setup(upstream)

    result = await _dispatch(app, services, body=body)

    assert result.status_code == status
    assert result.retryable is False
    assert result.error["code"] == code
    assert result.error["status"] == status
    assert result.error["message"]
    assert result.response is None
    assert upstream.calls == []


async def test_a_model_the_owner_disabled_is_not_found():
    app, services = _setup(_Upstream())

    result = await _dispatch(app, services, user_ctx=_owner(disabled_models=[MODEL]))

    assert (result.status_code, result.error["code"], result.retryable) == (
        404,
        "model_not_found",
        False,
    )


async def test_a_body_that_is_not_an_object_is_final():
    app, services = _setup(_Upstream())

    result = await _dispatch(app, services, body=["not", "an", "object"])

    assert (result.status_code, result.error["code"], result.retryable) == (
        400,
        "invalid_request",
        False,
    )


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (_StatusError(503), 503, "service_unavailable"),
        (_StatusError(429), 429, "rate_limited"),
        (_StatusError(502), 502, "upstream_error"),
        (RuntimeError("connection reset"), 500, "upstream_error"),
    ],
)
async def test_upstream_failures_may_be_retried(error, status, code):
    app, services = _setup(_Upstream(error=error))

    result = await _dispatch(app, services)

    assert result.status_code == status
    assert result.retryable is True
    assert result.timed_out is False
    assert result.error["code"] == code
    assert result.error["status"] == status
    # The handler logged the failed request; its id comes back with the error.
    row = await _logged_row(services)
    assert result.request_id == row["request_id"]


class _Unreachable(_Upstream):
    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        # As the HTTP library does, keep the error in the frame that raises it.
        refused = OSError("connection refused")
        raise refused


async def test_a_failed_item_releases_its_prompt():
    """Its error, kept, would hold the prompt until a full garbage collection."""

    class _Prompt(str):
        """A prompt a weak reference can follow."""

    app, services = _setup(_Unreachable())
    services.log_store = None  # It keeps the row it was given, with the prompt.

    async def item() -> weakref.ref[_Prompt]:
        prompt = _Prompt("hello")
        result = await _dispatch(
            app, services, body=_body(messages=[{"role": "user", "content": prompt}])
        )
        assert result.error["code"] == "upstream_error"
        return weakref.ref(prompt)

    gc.collect()
    gc.disable()
    # pytest keeps each log record, and with it the error the record names.
    logging.disable(logging.CRITICAL)
    try:
        prompt = await item()
        assert prompt() is None
    finally:
        logging.disable(logging.NOTSET)
        gc.enable()


async def test_an_unexpected_exception_is_reported_not_raised(monkeypatch):
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("handler bug")

    from serving.servers.routers import completions

    monkeypatch.setattr(completions, "execute_chat", broken)
    app, services = _setup(_Upstream())

    result = await _dispatch(app, services)

    assert (result.status_code, result.error["code"], result.retryable) == (
        500,
        "upstream_error",
        True,
    )
    assert "handler bug" not in result.error["message"]


async def test_an_attempt_past_its_deadline_times_out():
    app, services = _setup(_Upstream(delay=5.0))

    result = await _dispatch(app, services, timeout_s=0.05)

    assert (result.status_code, result.error["code"], result.retryable) == (504, "timeout", True)
    assert result.timed_out is True


@pytest.mark.parametrize(
    "error",
    [_StatusError(504), TimeoutError()],
    ids=["upstream-504", "timeout-error"],
)
async def test_an_upstream_timeout_is_marked_timed_out(error):
    # A 504 from the upstream, or the upstream call's own timeout (answered
    # 500, with the timeout as its cause): the scheduler does not retry these.
    app, services = _setup(_Upstream(error=error))

    result = await _dispatch(app, services)

    assert result.timed_out is True
    assert result.error is not None
    # Both read as the documented ``timeout``. The upstream call's own timeout
    # was stored as the surface answered it, ``upstream_error`` 500 "Internal
    # server error", which blamed the gateway for a generation that ran past
    # the limit and gave the owner no hint to lower ``max_tokens``.
    assert (result.status_code, result.error["code"], result.error["status"]) == (
        504,
        "timeout",
        504,
    )
    if isinstance(error, TimeoutError):
        assert result.error["message"] == "The upstream did not answer within its timeout."
    # The upstream may have run, and charged, after the answer was lost.
    assert result.cost_status == "unknown"


async def test_no_available_route_is_reported_as_such_and_retried(monkeypatch):
    """Every route held out (open circuits, weight 0): a 503 that names no endpoint.

    The chat surface answers it with a generic "Internal server error", which
    in a result read as a fault of the gateway, not a model waiting to
    recover; the item says what the Messages surface says for the same case.
    """
    from unittest.mock import AsyncMock

    from routing.routers import AllCircuitsOpenError

    upstream = _Upstream()
    app, services = _setup(upstream)
    monkeypatch.setattr(
        services.router,
        "chat_completion",
        AsyncMock(
            side_effect=AllCircuitsOpenError(
                f"No admissible route for model {MODEL}: {MODEL}:local-1=circuit_open"
            )
        ),
    )

    result = await _dispatch(app, services)

    assert result.error is not None
    assert (result.status_code, result.error["code"], result.retryable) == (
        503,
        "service_unavailable",
        True,
    )
    assert result.error["message"] == f"No provider is currently available for model '{MODEL}'"
    # The owner is told nothing about the deployment's endpoints.
    assert "circuit_open" not in result.error["message"]
    assert result.timed_out is False
    assert upstream.calls == []


async def test_media_no_enabled_route_accepts_fails_the_item_without_a_retry(monkeypatch):
    """No enabled route takes the item's media: a 400, which a retry cannot change.

    Routing raises it only over a model's whole route; a batch range keeps the
    503 above. Wherever it reaches the item, the item fails at once, and the
    owner is told the model and the media, never an endpoint.
    """
    from unittest.mock import AsyncMock

    from routing.routers import UnsupportedInputModalityError

    upstream = _Upstream()
    app, services = _setup(upstream)
    monkeypatch.setattr(
        services.router,
        "chat_completion",
        AsyncMock(
            side_effect=UnsupportedInputModalityError(
                f"No route for model {MODEL} accepts input modalities ['image']: "
                f"filtered out {MODEL}:local-1",
                model_id=MODEL,
                modalities={"image"},
            )
        ),
    )

    result = await _dispatch(app, services)

    assert result.error is not None
    assert (result.status_code, result.error["code"], result.retryable) == (
        400,
        "invalid_request",
        False,
    )
    assert result.error["message"].startswith(
        f"Model '{MODEL}' has no enabled route that accepts image input"
    )
    assert "local-1" not in result.error["message"]
    assert upstream.calls == []


async def test_a_model_whose_route_has_no_key_left_is_reported_as_unavailable():
    """Its only route lost its key: no route could take the item, as for open circuits.

    The chat surface answers a route holding no key at all with 503 and the
    generic "Internal server error", which in a result reads as a fault of the
    gateway; the item says what it says when every circuit is open, and nothing
    of the provider the operator's text names.
    """
    from serving.adapters.key_pool import KeyPoolEmpty

    upstream = _Upstream(error=KeyPoolEmpty.for_provider("zai"))
    app, services = _setup(upstream)

    result = await _dispatch(app, services)

    assert result.error is not None
    assert (result.status_code, result.error["code"], result.retryable) == (
        503,
        "service_unavailable",
        True,
    )
    assert result.error["message"] == f"No provider is currently available for model '{MODEL}'"
    assert "zai" not in result.error["message"]
    assert result.timed_out is False


async def test_a_connection_that_timed_out_opening_is_retried_not_timed_out():
    """Opening the connection timed out: nothing was sent, as with a refused connection.

    ``aiohttp.ConnectionTimeoutError`` is a ``TimeoutError`` too, and was taken
    for a generation running past every limit, which the scheduler fails at once
    without a retry: a host that dropped connections for a few seconds failed
    every item in flight for good.
    """
    import aiohttp

    app, services = _setup(_Upstream(error=aiohttp.ConnectionTimeoutError()))

    result = await _dispatch(app, services)

    assert result.timed_out is False
    assert result.retryable is True


async def test_cancellation_propagates():
    upstream = _Upstream(delay=5.0)
    app, services = _setup(upstream)
    task = asyncio.create_task(_dispatch(app, services))
    for _ in range(100):
        if upstream.calls:
            break
        await asyncio.sleep(0.001)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


def _model_queued(retry_after: float | None = 30.0) -> BaseException:
    """The upstream's "model queued" 503, as ``serving.http`` raises it."""
    from serving.exceptions import UpstreamModelQueued

    error = UpstreamModelQueued(
        request_info=MagicMock(), history=(), status=503, message="Service Unavailable"
    )
    error.retry_after = retry_after
    error.error_body = (
        '{"error": {"message": "batch-model is queued on the cluster, waiting for a GPU.",'
        ' "type": "model_queued", "code": "model_queued"}}'
    )
    return error


@pytest.mark.parametrize(
    ("retry_after", "requeue_after"),
    [
        (30.0, 30.0),
        (0.0, 0.0),
        (None, 120.0),
        (-1.0, 120.0),
        (float("inf"), 120.0),
        (float("nan"), 120.0),
        (1e300, 168 * 3600.0),
    ],
)
async def test_a_model_queued_answer_is_requeued_not_failed(retry_after, requeue_after):
    app, services = _setup(_Upstream(error=_model_queued(retry_after)))

    result = await _dispatch(app, services)

    assert result.status_code == 503
    assert result.error["code"] == "model_queued"
    assert "waiting for a GPU" in result.error["message"]
    assert result.requeue_after == requeue_after
    assert result.cost_status == "not_billed"
    # The log row names the type, which is what the failed-request alert skips.
    row = await _logged_row(services)
    assert row["error"].startswith("UpstreamModelQueued:")


async def test_model_queued_answers_never_open_the_circuit():
    upstream = _Upstream(error=_model_queued())
    app, services = _setup(upstream)

    for _ in range(10):
        result = await _dispatch(app, services)
        assert result.error["code"] == "model_queued"

    # Every attempt reached the upstream: no breaker took the route out.
    assert len(upstream.calls) == 10
