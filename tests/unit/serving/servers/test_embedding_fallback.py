"""Unit tests for ``FallbackEmbeddingAdapter``.

Embedding models dispatch to a single adapter object, so multi-route embedding
models are wired through ``FallbackEmbeddingAdapter``, which tries each backend
in order and falls through on failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import weakref
from functools import partial
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from serving.adapters.key_pool import KeyPoolExhausted
from serving.adapters.upstream_limiter import UpstreamSaturated
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter


class _StubAdapter:
    """Minimal adapter stub exposing the embedding-relevant surface."""

    def __init__(
        self,
        *,
        provider: str,
        response: dict[str, Any] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.config = SimpleNamespace(
            provider=provider,
            pricing={"prompt": "0", "completion": "0"},
            endpoint_id=f"emb:{provider}",
        )
        self._response = response if response is not None else {"provider": provider}
        self._raises = raises
        self.calls = 0

    async def embeddings(self, input_data, **params):
        self.calls += 1
        if self._raises is not None:
            raise self._raises
        return self._response


class _RoutingStub:
    """Adapter stub that raises for inputs in ``fail_inputs`` and otherwise
    echoes which backend served — used to route concurrent requests to
    different backends through the same wrapper.
    """

    def __init__(self, *, provider: str, fail_inputs: frozenset[str] = frozenset()) -> None:
        self.config = SimpleNamespace(
            provider=provider,
            pricing={"prompt": "0", "completion": "0"},
            endpoint_id=f"emb:{provider}",
        )
        self._fail = set(fail_inputs)

    async def embeddings(self, input_data, **params):
        if input_data in self._fail:
            raise RuntimeError(f"{self.config.provider} refuses {input_data}")
        return {"served_by": self.config.provider, "input": input_data}


def _upstream_error(
    status: int, *, error_type: type[aiohttp.ClientResponseError] = aiohttp.ClientResponseError
) -> aiohttp.ClientResponseError:
    """An upstream's HTTP error answer, shaped as ``serving.http`` raises one."""
    return error_type(
        SimpleNamespace(real_url="http://emb.invalid/v1/embeddings"),  # type: ignore[arg-type]
        (),
        status=status,
        message="Upstream error",
    )


def test_requires_at_least_one_adapter():
    with pytest.raises(ValueError):
        FallbackEmbeddingAdapter([])


@pytest.mark.asyncio
async def test_primary_success_does_not_touch_fallback():
    primary = _StubAdapter(provider="primary", response={"ok": "primary"})
    secondary = _StubAdapter(provider="staging")
    wrapper = FallbackEmbeddingAdapter([primary, secondary])

    result = await wrapper.embeddings("hello")

    assert result == {"ok": "primary"}
    assert primary.calls == 1
    assert secondary.calls == 0
    assert wrapper.serving_config.provider == "primary"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 422])
async def test_an_input_rejection_is_raised_without_trying_the_next_route(status):
    """A 400 or 422 rejects the request's input itself (issue #2063).

    Every route would be sent the same input and reject it the same way, so
    sending it on only doubled the latency and showed the caller's input to a
    second backend.
    """
    rejection = _upstream_error(status)
    primary = _StubAdapter(provider="primary", raises=rejection)
    secondary = _StubAdapter(provider="staging", response={"ok": "staging"})
    wrapper = FallbackEmbeddingAdapter([primary, secondary])

    with pytest.raises(aiohttp.ClientResponseError) as raised:
        await wrapper.embeddings("hello")

    assert raised.value is rejection
    assert primary.calls == 1
    assert secondary.calls == 0
    assert wrapper.serving_config.provider == "primary"


@pytest.mark.asyncio
async def test_an_input_rejection_from_a_fallback_route_ends_the_walk_there():
    primary = _StubAdapter(provider="primary", raises=_upstream_error(502))
    rejection = _upstream_error(422)
    secondary = _StubAdapter(provider="staging", raises=rejection)
    tertiary = _StubAdapter(provider="tertiary", response={"ok": "tertiary"})
    wrapper = FallbackEmbeddingAdapter([primary, secondary, tertiary])

    with pytest.raises(aiohttp.ClientResponseError) as raised:
        await wrapper.embeddings("hello")

    assert raised.value is rejection
    assert tertiary.calls == 0
    # Attributed to the route that rejected it, not to the primary.
    assert wrapper.serving_config.provider == "staging"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_failure",
    [
        # Any other 4xx can be the route's own and another route may serve the
        # request: its key refused (401, 407), a model it has not loaded (404),
        # a smaller body limit (413), a timeout or rate limit (408, 429).
        *(
            pytest.param(partial(_upstream_error, status), id=str(status))
            for status in (401, 404, 413, 429, 503)
        ),
        pytest.param(TimeoutError, id="timeout"),
        # Refused by this gateway before anything was sent: the next route has
        # its own keys and its own outbound slots.
        pytest.param(lambda: KeyPoolExhausted("no usable key"), id="no-usable-key"),
        pytest.param(lambda: UpstreamSaturated("no outbound slot"), id="no-outbound-slot"),
    ],
)
async def test_any_other_failure_falls_back_to_the_next_route(make_failure):
    primary = _StubAdapter(provider="primary", raises=make_failure())
    secondary = _StubAdapter(provider="staging", response={"ok": "staging"})
    wrapper = FallbackEmbeddingAdapter([primary, secondary])

    result = await wrapper.embeddings("hello")

    assert result == {"ok": "staging"}
    assert primary.calls == 1
    assert secondary.calls == 1
    assert wrapper.serving_config.provider == "staging"


class _Down(_StubAdapter):
    async def embeddings(self, input_data, **params):
        raise _upstream_error(503)


class _Unreachable(_StubAdapter):
    async def embeddings(self, input_data, **params):
        # As the HTTP library does, keep the error in the frame that raises it.
        refused = OSError("connection refused")
        raise refused


class _ClientLeaves(_StubAdapter):
    async def embeddings(self, input_data, **params):
        raise asyncio.CancelledError


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("routes", "outcome"),
    [
        ([_Down, _StubAdapter], None),
        ([_Unreachable, _Unreachable, _StubAdapter], None),
        ([_Down, _Down], aiohttp.ClientResponseError),
        ([_Unreachable, _Down], aiohttp.ClientResponseError),
        ([_Down, _ClientLeaves], asyncio.CancelledError),
    ],
    ids=["second_serves", "third_serves", "every_route_fails", "first_unreachable", "cancelled"],
)
async def test_a_request_with_a_failed_route_releases_its_input(monkeypatch, routes, outcome):
    """A failed route's error, kept, would hold the input until a full garbage collection."""

    class _Input(list):
        """An input a weak reference can follow."""

    # pytest keeps each log record, and with it the error the record names.
    monkeypatch.setattr("serving.servers.embedding_fallback.logger.disabled", True)
    wrapper = FallbackEmbeddingAdapter(
        [route(provider=f"p{number}") for number, route in enumerate(routes)]
    )

    async def request():
        input_data = _Input(["hello"])
        with contextlib.nullcontext() if outcome is None else pytest.raises(outcome):
            await wrapper.embeddings(input_data)
        return weakref.ref(input_data)

    gc.collect()
    gc.disable()
    try:
        input_data = await request()
        assert input_data() is None
    finally:
        gc.enable()


@pytest.mark.asyncio
async def test_every_route_failing_is_attributed_to_the_last_route():
    """The request's answer is the last route's error, so it names that route."""
    primary = _StubAdapter(provider="primary", raises=_upstream_error(503))
    last_error = _upstream_error(502)
    secondary = _StubAdapter(provider="staging", raises=last_error)
    wrapper = FallbackEmbeddingAdapter([primary, secondary])

    with pytest.raises(aiohttp.ClientResponseError) as raised:
        await wrapper.embeddings("hello")

    assert raised.value is last_error
    assert wrapper.serving_config.provider == "staging"


@pytest.mark.asyncio
async def test_cancellation_is_not_swallowed():
    """BaseException (e.g. cancellation) must propagate, not trigger fallback."""
    primary = _StubAdapter(provider="primary", raises=asyncio.CancelledError())
    secondary = _StubAdapter(provider="staging", response={"ok": "staging"})
    wrapper = FallbackEmbeddingAdapter([primary, secondary])

    with pytest.raises(asyncio.CancelledError):
        await wrapper.embeddings("hello")

    assert secondary.calls == 0


@pytest.mark.asyncio
async def test_concurrent_requests_get_isolated_serving_config():
    """Two concurrent requests through the same shared wrapper, routed to
    different backends, must each see their own serving_config — even when the
    attribution is read after a further await (where a shared instance attribute
    would be clobbered by the other request).
    """
    primary = _RoutingStub(provider="primary", fail_inputs=frozenset({"to-staging"}))
    staging = _RoutingStub(provider="staging")
    wrapper = FallbackEmbeddingAdapter([primary, staging])

    both_served = asyncio.Event()
    pending = {"count": 2}

    async def call(text):
        resp = await wrapper.embeddings(text)
        served = resp["served_by"]
        # Force an await between serving and reading attribution: wait until
        # BOTH requests have served (and thus both have written their served
        # config) before either reads it back.
        pending["count"] -= 1
        if pending["count"] == 0:
            both_served.set()
        await both_served.wait()
        return served, wrapper.serving_config.provider

    results = await asyncio.gather(call("to-staging"), call("normal"))

    # "to-staging" is refused by primary and served by staging; "normal" is
    # served by primary. Each request's attribution must match who served it.
    for served_by, attributed in results:
        assert served_by == attributed, (served_by, attributed)
    assert sorted(served for served, _ in results) == ["primary", "staging"]
