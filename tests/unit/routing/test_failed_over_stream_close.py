"""Closing a stream that failed over ends the upstream call that was serving it.

A caller that stops between chunks -- a client that no longer reads, then hangs up --
leaves the router suspended at its ``yield``. The call it was reading holds an outbound
slot until it is closed. Letting the router's frame go would close it a moment later, but
after a failed attempt that error's traceback keeps the frame, so the router has to close
the call itself. The collector is off here because it hides the difference.
"""

from __future__ import annotations

import asyncio
import gc
from typing import TYPE_CHECKING, Any

import pytest

from routing.offload import OffloadPolicy
from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator

MESSAGES = [{"role": "user", "content": "hi"}]


class _Refused(Exception):
    status = 400


class _Upstream(BaseAdapter):
    """An upstream that streams for ever, and counts its calls still open."""

    def __init__(self, name: str, *, fails: bool = False, silent: bool = False) -> None:
        super().__init__(
            ModelConfig(
                id="m",
                name="m",
                provider=name,
                base_url="http://localhost:8000/v1" if silent else f"https://{name}.example/v1",
                endpoint_id=f"m:{name}",
                route_metadata={"route_id": name},
            )
        )
        self.fails = fails
        self.silent = silent
        self.open = 0

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:  # pragma: no cover - only streams here
        raise NotImplementedError

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[dict[str, Any], None]:
        if self.fails:
            raise _Refused("refused")
        self.open += 1
        try:
            if self.silent:
                await asyncio.Event().wait()
            while True:
                yield {"choices": [{"index": 0, "delta": {"content": "ok"}}]}
        finally:
            self.open -= 1


class _Policies:
    def __init__(self, policy: OffloadPolicy | None) -> None:
        self.policy = policy

    def get_offload_policy(self, model_id: str) -> OffloadPolicy | None:
        return self.policy


@pytest.fixture
def no_collector() -> Iterator[None]:
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["served_first", "first_refused", "offloaded"])
async def test_closing_the_stream_closes_the_call_that_serves_it(
    no_collector: None, why: str
) -> None:
    first = _Upstream("first", fails=why == "first_refused", silent=why == "offloaded")
    second = _Upstream("second")
    policy = OffloadPolicy(route_id="second", wait_seconds=0.02) if why == "offloaded" else None
    router = FixedRouter(offload_policy_resolver=_Policies(policy))
    routes = [(first, 1.0 - 1e-9), (second, 1e-9)] if why != "served_first" else [(second, 1.0)]
    router.register_route("m", routes)

    stream = router.stream_chat_completion("m", MESSAGES)
    async for chunk in stream:
        if chunk["choices"]:
            break
    assert second.open == 1

    await stream.aclose()

    assert second.open == 0
    assert first.open == 0
