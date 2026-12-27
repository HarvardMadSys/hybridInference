"""What a call leaves behind does not hold its prompt.

A connection keeps the context it was opened in until it closes, and the pool reuses a
connection for as long as requests keep coming. The gate's check of an attempt is published
in that context, so a check that kept the prompt would keep one for each connection.
"""

from __future__ import annotations

import contextvars
import gc
import weakref
from typing import TYPE_CHECKING, Any

import pytest

from routing.backends import LeafBackend
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.routing_runtime.fence import RoutingSecurityGate
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

pytestmark = pytest.mark.unit


class _Prompt(list):  # type: ignore[type-arg]
    """A message list a weak reference can follow."""


class _Opens(BaseAdapter):
    """Keeps a copy of its context, as each connection opened during a call does."""

    def __init__(self, *, fails: bool = False) -> None:
        super().__init__(
            ModelConfig(
                id="m",
                name="m",
                provider="p",
                base_url="https://p.example/v1",
                endpoint_id="m:p",
            )
        )
        self.fails = fails
        self.kept: list[contextvars.Context] = []

    def _open(self) -> None:
        req_ctx.validate_upstream_send(self)
        self.kept.append(contextvars.copy_context())
        if self.fails:
            raise ConnectionResetError

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        self._open()
        return self.format_response(content="ok", model="m")

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[dict[str, Any], None]:
        self._open()
        yield {"choices": []}
        yield {"choices": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["chat", "chat_fails", "stream", "stream_fails", "stream_closed"])
async def test_a_connection_does_not_keep_the_prompt_it_was_opened_for(how: str) -> None:
    adapter = _Opens(fails=how.endswith("fails"))
    leaf = LeafBackend(
        adapter,
        endpoint_id="m:p",
        model_id="m",
        dispatch_gate=RoutingSecurityGate(),
    )

    async def call() -> weakref.ref[_Prompt]:
        prompt = _Prompt([{"role": "user", "content": "hi"}])
        try:
            if how.startswith("chat"):
                await leaf.chat_completion(prompt, max_tokens=5)
            else:
                stream = leaf.stream_chat_completion(prompt, max_tokens=5)
                async for _ in stream:
                    if how == "stream_closed":
                        break
                await stream.aclose()
        except ConnectionResetError:
            assert adapter.fails
        return weakref.ref(prompt)

    prompt = await call()
    gc.collect()

    assert len(adapter.kept) == 1
    assert prompt() is None
    # Without the prompt nothing can be checked, so nothing may be sent.
    with pytest.raises(RuntimeError, match="the attempt has ended"):
        adapter.kept[0].run(req_ctx.validate_upstream_send, adapter)


class _Rotates(_Opens):
    """Sends a request with its first key, then again with its second."""

    def _open(self) -> None:
        for key in ("first", "second"):
            req_ctx.validate_upstream_send(self, api_key=key)


class _Gate:
    """Records what each send was checked with."""

    def __init__(self) -> None:
        self.sends: list[tuple[str, Any, Any]] = []

    def check_attempt(self, **given: Any) -> None:
        if given["at_send_time"]:
            self.sends.append((given["selected_api_key"], given["messages"], given["params"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_each_send_of_an_attempt_is_checked_with_its_prompt(streaming: bool) -> None:
    gate = _Gate()
    leaf = LeafBackend(_Rotates(), endpoint_id="m:p", model_id="m", dispatch_gate=gate)
    prompt = [{"role": "user", "content": "hi"}]

    if streaming:
        async for _ in leaf.stream_chat_completion(prompt, max_tokens=5):
            pass
    else:
        await leaf.chat_completion(prompt, max_tokens=5)

    assert gate.sends == [(key, prompt, {"max_tokens": 5}) for key in ("first", "second")]


@pytest.mark.asyncio
async def test_guarded_stream_skips_attempt_state_push_after_first_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After chunk 1 commits, ``_GuardedStreamIterator`` delegates directly without re-pushing."""
    from serving.adapters import attempt_context

    push_calls = 0
    orig_push = attempt_context.push_attempt_state

    def counting_push(**kwargs: Any) -> Any:
        nonlocal push_calls
        push_calls += 1
        return orig_push(**kwargs)

    monkeypatch.setattr(attempt_context, "push_attempt_state", counting_push)

    class _ManyChunks(_Opens):
        async def stream_chat_completion(
            self, messages: list[dict[str, Any]], **params: Any
        ) -> AsyncGenerator[dict[str, Any], None]:
            self._open()
            for i in range(5):
                yield {"choices": [{"delta": {"content": str(i)}}]}

    adapter = _ManyChunks()
    leaf = LeafBackend(
        adapter,
        endpoint_id="m:p",
        model_id="m",
        dispatch_gate=RoutingSecurityGate(),
    )
    chunks = [
        chunk async for chunk in leaf.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]
    assert len(chunks) == 5
    assert push_calls == 1
    with pytest.raises(RuntimeError, match="the attempt has ended"):
        adapter.kept[0].run(req_ctx.validate_upstream_send, adapter)
