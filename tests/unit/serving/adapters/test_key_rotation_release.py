"""A request that needed more than one key leaves nothing behind once it is over.

The adapter remembers the error of a key it moved on from. That error's traceback holds
the adapter's frame, which holds the request: the two together would keep the prompt
until a full garbage collection. The collector is off here because it hides the
difference.
"""

from __future__ import annotations

import asyncio
import gc
import weakref
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NoReturn

import aiohttp
import pytest

from routing.backends import LeafBackend
from routing.endpoints import endpoint_id_for_adapter
from serving.adapters.base import ModelConfig
from serving.adapters.key_pool import KeyPoolEmpty
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import UpstreamSaturated
from serving.routing_runtime.fence import RoutingSecurityGate

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = pytest.mark.unit


class _Prompt(str):
    """A prompt a weak reference can follow."""


class _Upstream:
    """An upstream that answers the *limited* keys 429 and serves the others."""

    def __init__(self, limited: set[str]) -> None:
        self.limited = limited
        self.keys: list[str] = []

    def _admit(self, headers: dict[str, str]) -> None:
        self.keys.append(headers["Authorization"].removeprefix("Bearer "))
        if self.keys[-1] in self.limited:
            request = SimpleNamespace(real_url="https://api.example.com/v1/chat/completions")
            raise aiohttp.ClientResponseError(request, (), status=429)  # type: ignore[arg-type]

    async def json_post(self, url: str, *, headers: dict[str, str], **_kw: Any) -> dict[str, Any]:
        self._admit(headers)
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}

    async def stream_post(
        self, url: str, *, headers: dict[str, str], **_kw: Any
    ) -> AsyncIterator[str]:
        self._admit(headers)
        yield 'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}'
        yield "data: [DONE]"


@pytest.fixture
def no_collector() -> Iterator[None]:
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


async def _no_free_slot() -> NoReturn:
    """Fail as the limiter does: the error it raises leads back to a timeout."""

    async def wait() -> NoReturn:
        raise TimeoutError

    try:
        await wait()
    except TimeoutError:
        raise UpstreamSaturated("no slot") from None


def _adapter(upstream: Any) -> OpenAICompatAdapter:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="m",
            name="m",
            provider="example",
            base_url="https://api.example.com/v1",
            api_keys=["first", "second"],
        )
    )
    adapter.http = upstream
    return adapter


def _saturate(monkeypatch: pytest.MonkeyPatch, adapter: OpenAICompatAdapter, busy: str) -> None:
    """Leave no slot free at once, and none at all for the key *busy*."""
    take_slot = adapter._acquire_upstream_slot

    async def slot_for(key: str) -> Any:
        return await (_no_free_slot() if key == busy else take_slot(key))

    monkeypatch.setattr(adapter, "_try_upstream_slot", lambda _key: None)
    monkeypatch.setattr(adapter, "_acquire_upstream_slot", slot_for)


async def _request(
    adapter: OpenAICompatAdapter | LeafBackend, streaming: bool
) -> tuple[type[Exception] | None, weakref.ref[_Prompt]]:
    """Send one request; return what it failed with, and what is left of its prompt."""
    prompt = _Prompt("hi")
    messages = [{"role": "user", "content": prompt}]
    failure = None
    try:
        if streaming:
            async for _ in adapter.stream_chat_completion(messages):
                pass
        else:
            await adapter.chat_completion(messages)
    except Exception as exc:
        failure = type(exc)
    # The event loop closes unfinished async generators a few turns later.
    for _ in range(20):
        await asyncio.sleep(0)
    return failure, weakref.ref(prompt)


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_collector")
@pytest.mark.parametrize("streaming", [False, True], ids=["chat", "stream"])
@pytest.mark.parametrize("second_serves", [True, False], ids=["second_serves", "every_key_fails"])
@pytest.mark.parametrize("first", ["limited", "saturated"])
async def test_a_request_that_changed_keys_releases_its_prompt(
    monkeypatch: pytest.MonkeyPatch, first: str, second_serves: bool, streaming: bool
) -> None:
    upstream = _Upstream({"first"} if second_serves else {"first", "second"})
    adapter = _adapter(upstream)
    if first == "saturated":
        _saturate(monkeypatch, adapter, "first")

    failure, prompt = await _request(adapter, streaming)

    assert upstream.keys == (["first", "second"] if first == "limited" else ["second"])
    assert failure is (None if second_serves else aiohttp.ClientResponseError)
    assert prompt() is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_collector")
@pytest.mark.parametrize("handling", [False, True], ids=["alone", "after_another_error"])
@pytest.mark.parametrize("second", ["serves", "fails", "saturated"])
async def test_a_request_whose_first_key_got_no_connection_releases_its_prompt(
    monkeypatch: pytest.MonkeyPatch, second: str, handling: bool
) -> None:
    class _FirstUnreachable(_Upstream):
        def _admit(self, headers: dict[str, str]) -> None:
            super()._admit(headers)
            if self.keys == ["first"]:
                # As the HTTP library does, keep the error in the frame that raises it.
                refused = aiohttp.ClientConnectionError("connection refused")
                raise refused

    upstream = _FirstUnreachable({"second"} if second == "fails" else set())
    adapter = _adapter(upstream)
    if second == "saturated":
        _saturate(monkeypatch, adapter, "second")

    try:
        if handling:  # the caller asks while it still handles another error
            raise RuntimeError("another route failed")
    except RuntimeError:
        failure, prompt = await _request(adapter, streaming=False)
    else:
        failure, prompt = await _request(adapter, streaming=False)

    assert upstream.keys == ["first"] + ["second"] * (second != "saturated")
    expected = {"fails": aiohttp.ClientResponseError, "saturated": UpstreamSaturated}
    assert failure is expected.get(second)
    assert prompt() is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_collector")
@pytest.mark.parametrize("streaming", [False, True], ids=["chat", "stream"])
@pytest.mark.parametrize("gated", [False, True], ids=["adapter", "gate"])
async def test_a_request_without_a_key_releases_its_prompt(gated: bool, streaming: bool) -> None:
    adapter = _adapter(_Upstream(set()))
    for key in ("first", "second"):
        assert adapter._key_pool is not None
        adapter._key_pool.remove_key(key)
    # The gateway asks its gate first, which refuses the route before the adapter can.
    gate = RoutingSecurityGate() if gated else None
    route = LeafBackend(
        adapter, endpoint_id=endpoint_id_for_adapter(adapter), model_id="m", dispatch_gate=gate
    )

    failure, prompt = await _request(route, streaming)

    assert failure is KeyPoolEmpty
    assert prompt() is None
