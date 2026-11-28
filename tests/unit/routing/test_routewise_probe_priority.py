"""Probe priority must survive a lazy adapter generator's first __anext__.

The latency probe used to scope its priority context around the call that
*created* the streaming generator. OpenAICompatAdapter builds the request body
on the first iteration, so the priority never reached sglang: the probe was
ranked below the traffic it was measuring. These tests drive a real adapter and
assert the body it actually sent, plus the context's behaviour on the exit
paths (content, exception, cancellation).
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from routing import prefill_load
from routing.routewise.router import RouteWiseRouter
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.utils import context as req_ctx

_CONTENT = (
    'data: {"id":"x","object":"chat.completion.chunk","created":1,'
    '"model":"m","choices":[{"index":0,"delta":{"role":"assistant",'
    '"content":"Hi"},"finish_reason":null}]}\n\n'
)
_DONE = "data: [DONE]\n\n"


def _real_adapter(*, priority_scheduling: bool) -> tuple[OpenAICompatAdapter, dict[str, Any]]:
    config = ModelConfig(
        id="probe-model",
        name="Probe",
        provider="sglang",
        base_url="http://mock.local/v1",
        provider_model_id="probe-model",
        priority_scheduling=priority_scheduling,
    )
    adapter = OpenAICompatAdapter(config)
    adapter.http = MagicMock()
    captured: dict[str, Any] = {}

    async def _stream_post(*, url, json, headers, timeout):
        # Build the payload here: a lazy generator only exists once __anext__
        # pulls it, which is the lifetime bug this regression pins.
        captured.update(json)
        yield _CONTENT
        yield _DONE

    adapter.http.stream_post = _stream_post
    return adapter, captured


class _LazyStream:
    """Minimal lazy async generator that records the context at first pull."""

    def __init__(self, seen: list[Any], failure: BaseException | None = None) -> None:
        self._seen = seen
        self._failure = failure
        self.closed = False

    def __aiter__(self) -> _LazyStream:
        return self

    async def __anext__(self) -> str:
        self._seen.append(req_ctx.get().get(req_ctx.UPSTREAM_PRIORITY))
        if self._failure is not None:
            raise self._failure
        return _CONTENT

    async def aclose(self) -> None:
        self.closed = True


class _LazyAdapter:
    def __init__(self, stream: _LazyStream, *, priority_scheduling: bool = True) -> None:
        self.config = MagicMock()
        self.config.priority_scheduling = priority_scheduling
        self._stream = stream

    def stream_chat_completion(self, *_args: Any, **_kwargs: Any) -> _LazyStream:
        return self._stream


@pytest.mark.unit
@pytest.mark.asyncio
async def test_probe_priority_reaches_a_real_adapters_payload() -> None:
    adapter, captured = _real_adapter(priority_scheduling=True)

    ttft_ms = await RouteWiseRouter._measure_probe_ttft_ms(adapter)

    assert ttft_ms >= 0
    assert captured["priority"] == prefill_load.PRIORITY_INTERACTIVE == 20
    assert captured["stream"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_probe_on_a_route_without_priority_scheduling_sends_no_priority() -> None:
    adapter, captured = _real_adapter(priority_scheduling=False)

    await RouteWiseRouter._measure_probe_ttft_ms(adapter)

    assert "priority" not in captured


@pytest.mark.unit
@pytest.mark.asyncio
async def test_probe_context_is_active_on_first_pull_and_restored_on_return() -> None:
    seen: list[Any] = []
    stream = _LazyStream(seen)

    with req_ctx.push(**{req_ctx.UPSTREAM_PRIORITY: 7}):
        await RouteWiseRouter._measure_probe_ttft_ms(_LazyAdapter(stream))
        assert req_ctx.get().get(req_ctx.UPSTREAM_PRIORITY) == 7

    assert seen == [prefill_load.PRIORITY_INTERACTIVE]
    assert stream.closed is True


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [RuntimeError("probe failed"), asyncio.CancelledError()],
    ids=["exception", "cancellation"],
)
async def test_probe_closes_and_restores_context_when_iteration_fails(failure) -> None:
    seen: list[Any] = []
    stream = _LazyStream(seen, failure=failure)

    with req_ctx.push(**{req_ctx.UPSTREAM_PRIORITY: 7}):
        with pytest.raises(type(failure)):
            await RouteWiseRouter._measure_probe_ttft_ms(_LazyAdapter(stream))
        assert req_ctx.get().get(req_ctx.UPSTREAM_PRIORITY) == 7

    assert seen == [prefill_load.PRIORITY_INTERACTIVE]
    assert stream.closed is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_probe_with_no_content_still_closes_and_restores_context() -> None:
    class _EmptyStream(_LazyStream):
        async def __anext__(self) -> str:
            self._seen.append(req_ctx.get().get(req_ctx.UPSTREAM_PRIORITY))
            raise StopAsyncIteration

    seen: list[Any] = []
    stream = _EmptyStream(seen)

    with req_ctx.push(**{req_ctx.UPSTREAM_PRIORITY: 7}):
        with pytest.raises(RuntimeError, match="probe_no_content"):
            await RouteWiseRouter._measure_probe_ttft_ms(_LazyAdapter(stream))
        assert req_ctx.get().get(req_ctx.UPSTREAM_PRIORITY) == 7

    assert seen == [prefill_load.PRIORITY_INTERACTIVE]
    assert stream.closed is True
