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

from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import UpstreamSaturated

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


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_collector")
@pytest.mark.parametrize("streaming", [False, True], ids=["chat", "stream"])
@pytest.mark.parametrize("second_serves", [True, False], ids=["second_serves", "every_key_fails"])
@pytest.mark.parametrize("first", ["limited", "saturated"])
async def test_a_request_that_changed_keys_releases_its_prompt(
    monkeypatch: pytest.MonkeyPatch, first: str, second_serves: bool, streaming: bool
) -> None:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="m",
            name="m",
            provider="example",
            base_url="https://api.example.com/v1",
            api_keys=["first", "second"],
        )
    )
    upstream = _Upstream({"first"} if second_serves else {"first", "second"})
    adapter.http = upstream  # type: ignore[assignment]
    if first == "saturated":
        take_slot = adapter._acquire_upstream_slot

        async def slot_for(key: str) -> Any:
            return await (_no_free_slot() if key == "first" else take_slot(key))

        # No key has a slot free at once, so each one's is waited for.
        monkeypatch.setattr(adapter, "_try_upstream_slot", lambda _key: None)
        monkeypatch.setattr(adapter, "_acquire_upstream_slot", slot_for)

    async def request() -> weakref.ref[_Prompt]:
        prompt = _Prompt("hi")
        messages = [{"role": "user", "content": prompt}]
        try:
            if streaming:
                async for _ in adapter.stream_chat_completion(messages):
                    pass
            else:
                await adapter.chat_completion(messages)
        except aiohttp.ClientResponseError as exc:
            assert exc.status == 429
            assert not second_serves
        else:
            assert second_serves
        return weakref.ref(prompt)

    prompt = await request()
    # The event loop closes unfinished async generators a few turns later.
    for _ in range(20):
        await asyncio.sleep(0)

    assert upstream.keys == (["first", "second"] if first == "limited" else ["second"])
    assert prompt() is None
