"""A request the next key served leaves nothing behind once it is over.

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
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = pytest.mark.unit


class _Prompt(str):
    """A prompt a weak reference can follow."""


class _FirstKeyLimited:
    """An upstream that answers the first key 429 and serves the second."""

    def __init__(self) -> None:
        self.keys: list[str] = []

    def _admit(self, headers: dict[str, str]) -> None:
        self.keys.append(headers["Authorization"].removeprefix("Bearer "))
        if self.keys[-1] == "first":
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


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_collector")
@pytest.mark.parametrize("streaming", [False, True], ids=["chat", "stream"])
async def test_a_request_the_next_key_served_releases_its_prompt(streaming: bool) -> None:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="m",
            name="m",
            provider="example",
            base_url="https://api.example.com/v1",
            api_keys=["first", "second"],
        )
    )
    upstream = _FirstKeyLimited()
    adapter.http = upstream  # type: ignore[assignment]

    async def request() -> weakref.ref[_Prompt]:
        prompt = _Prompt("hi")
        messages = [{"role": "user", "content": prompt}]
        if streaming:
            async for _ in adapter.stream_chat_completion(messages):
                pass
        else:
            await adapter.chat_completion(messages)
        return weakref.ref(prompt)

    prompt = await request()
    # The event loop closes unfinished async generators a few turns later.
    for _ in range(20):
        await asyncio.sleep(0)

    assert upstream.keys == ["first", "second"]
    assert prompt() is None
