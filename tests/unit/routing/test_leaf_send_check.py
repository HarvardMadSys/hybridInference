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
from serving.adapters import attempt_context
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.key_pool import KeyPool
from serving.routing_runtime.fence import RoutingSecurityGate
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

pytestmark = pytest.mark.unit


class _Prompt(list):  # type: ignore[type-arg]
    """A message list a weak reference can follow."""


class _Sentinel:
    """A weak-referenceable object to verify closures are not retained."""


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


class _KeyPoolStreamAdapter(BaseAdapter):
    """Emulates a cloud adapter that picks a key from its pool only at send time."""

    def __init__(self, key: str = "sk-live-key") -> None:
        super().__init__(
            ModelConfig(
                id="m",
                name="m",
                provider="p",
                base_url="https://p.example/v1",
                api_key=key,
                endpoint_id="m:p",
            )
        )
        self._key_pool = KeyPool([key], provider_label="p")
        self.sent_keys: list[str] = []

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        key = self._key_pool.snapshot_keys()[0]
        req_ctx.validate_upstream_send(self, api_key=key)
        self.sent_keys.append(key)
        return self.format_response(content="ok", model="m")

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[dict[str, Any], None]:
        key = self._key_pool.snapshot_keys()[0]
        req_ctx.validate_upstream_send(self, api_key=key)
        self.sent_keys.append(key)
        yield {"choices": [{"delta": {"content": "ok"}}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_send_validator_stays_strictly_send_time_while_dispatch_guard_runs_pre_attempt(
    streaming: bool,
) -> None:
    """Preserves RouteWise probe send validators on key-pool endpoints with ``RoutingSecurityGate``."""
    gate = RoutingSecurityGate()
    adapter = _KeyPoolStreamAdapter("sk-probe-key")
    leaf = LeafBackend(adapter, endpoint_id="m:p", model_id="m", dispatch_gate=gate)
    seen: list[tuple[str, str | None]] = []

    def _probe_like_send_validator(send_adapter: Any, selected_api_key: str | None = None) -> None:
        seen.append(("send", selected_api_key))
        gate.check_attempt(
            model_id="m",
            endpoint_id="m:p",
            adapter=send_adapter,
            selected_api_key=selected_api_key,
            at_send_time=True,
        )

    def _pre_attempt_guard() -> None:
        seen.append(("guard", None))

    prompt = [{"role": "user", "content": "probe"}]
    with (
        attempt_context.push_dispatch_guard(_pre_attempt_guard),
        attempt_context.push_attempt_state(send_validator=_probe_like_send_validator),
    ):
        if streaming:
            chunks = [chunk async for chunk in leaf.stream_chat_completion(prompt, max_tokens=5)]
            assert len(chunks) == 1
        else:
            reply = await leaf.chat_completion(prompt, max_tokens=5)
            assert reply["choices"][0]["message"]["content"] == "ok"

    assert adapter.sent_keys == ["sk-probe-key"]
    assert ("send", None) not in seen
    assert ("send", "sk-probe-key") in seen
    assert seen[0] == ("guard", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_outer_send_validator_runs_on_key_rotation_without_dispatch_gate_and_releases_refs(
    streaming: bool,
) -> None:
    """Outer send_validator runs on every key rotation even when ``dispatch_gate is None``."""

    class _RotatesAndKeeps(_Opens):
        def _open(self) -> None:
            for key in ("first", "second"):
                req_ctx.validate_upstream_send(self, api_key=key)
            self.kept.append(contextvars.copy_context())

    adapter = _RotatesAndKeeps()
    leaf = LeafBackend(adapter, endpoint_id="m:p", model_id="m", dispatch_gate=None)
    keys_seen: list[str | None] = []

    async def call() -> tuple[weakref.ref[_Prompt], weakref.ref[_Sentinel]]:
        prompt = _Prompt([{"role": "user", "content": "hi"}])
        sentinel = _Sentinel()

        def _outer_send(_a: Any, api_key: str | None = None) -> None:
            _ = sentinel
            keys_seen.append(api_key)

        with attempt_context.push_attempt_state(send_validator=_outer_send):
            if streaming:
                async for _ in leaf.stream_chat_completion(prompt, max_tokens=5):
                    pass
            else:
                await leaf.chat_completion(prompt, max_tokens=5)
        return weakref.ref(prompt), weakref.ref(sentinel)

    prompt_ref, sentinel_ref = await call()
    gc.collect()

    assert keys_seen == ["first", "second"]
    assert prompt_ref() is None
    assert sentinel_ref() is None
    assert len(adapter.kept) == 1
    with pytest.raises(RuntimeError, match="the attempt has ended"):
        adapter.kept[0].run(req_ctx.validate_upstream_send, adapter)


@pytest.mark.asyncio
async def test_guarded_stream_releases_prompt_and_validator_when_aborted_before_open() -> None:
    """Aborting on first pull drops retained prompt and guard references."""
    adapter = _Opens()
    leaf = LeafBackend(adapter, endpoint_id="m:p", model_id="m", dispatch_gate=None)
    abort = False

    async def run() -> tuple[weakref.ref[_Prompt], weakref.ref[_Sentinel]]:
        prompt = _Prompt([{"role": "user", "content": "hi"}])
        sentinel = _Sentinel()

        def _guard_check() -> None:
            _ = sentinel
            if abort:
                raise RuntimeError("aborted_before_open")

        with attempt_context.push_dispatch_guard(_guard_check):
            stream = leaf.stream_chat_completion(prompt, max_tokens=5)
        # Iterate outside the context so the captured dispatch guard fires on first pull.
        nonlocal abort
        abort = True
        with pytest.raises(RuntimeError, match="aborted_before_open"):
            await anext(stream)
        return weakref.ref(prompt), weakref.ref(sentinel)

    prompt_ref, sentinel_ref = await run()
    gc.collect()

    assert adapter.kept == []
    assert prompt_ref() is None
    assert sentinel_ref() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("with_gate", [False, True])
@pytest.mark.parametrize("with_send_validator", [False, True])
async def test_pooled_connection_does_not_retain_dispatch_guard_closure(
    streaming: bool,
    with_gate: bool,
    with_send_validator: bool,
) -> None:
    """LeafBackend clears dispatch guard inside the adapter so pooled connections leak nothing."""
    adapter = _Opens()
    leaf = LeafBackend(
        adapter,
        endpoint_id="m:p",
        model_id="m",
        dispatch_gate=RoutingSecurityGate() if with_gate else None,
    )
    guard_calls = 0
    send_calls = 0

    async def run() -> tuple[
        weakref.ref[_Prompt], weakref.ref[_Sentinel], weakref.ref[_Sentinel] | None
    ]:
        prompt = _Prompt([{"role": "user", "content": "hi"}])
        guard_sentinel = _Sentinel()
        send_sentinel = _Sentinel() if with_send_validator else None

        def _guard_check() -> None:
            nonlocal guard_calls
            _ = guard_sentinel
            guard_calls += 1

        def _send_check(_a: Any, _key: str | None = None) -> None:
            nonlocal send_calls
            _ = send_sentinel
            send_calls += 1

        updates: dict[str, Any] = {"model": "m", "provider": "p"}
        if with_send_validator:
            updates["send_validator"] = _send_check

        with (
            attempt_context.push_dispatch_guard(_guard_check),
            attempt_context.push_attempt_state(**updates),
        ):
            if streaming:
                async for _ in leaf.stream_chat_completion(prompt, max_tokens=5):
                    pass
            else:
                await leaf.chat_completion(prompt, max_tokens=5)
            # Outer router scope keeps both its dispatch guard and attempt state intact.
            assert attempt_context.get_dispatch_guard() is _guard_check
            assert attempt_context.get_attempt_state().model == "m"
            assert attempt_context.get_attempt_state().provider == "p"

        return (
            weakref.ref(prompt),
            weakref.ref(guard_sentinel),
            weakref.ref(send_sentinel) if send_sentinel is not None else None,
        )

    prompt_ref, guard_sentinel_ref, send_sentinel_ref = await run()
    gc.collect()

    assert len(adapter.kept) == 1
    assert guard_calls >= 2  # pre-attempt + send-time check inside _Opens._open
    assert send_calls == (1 if with_send_validator else 0)
    assert prompt_ref() is None
    assert guard_sentinel_ref() is None
    if send_sentinel_ref is not None:
        assert send_sentinel_ref() is None
    # Cleared inside the copied connection context, while router fields stay preserved.
    assert adapter.kept[0].run(attempt_context.get_dispatch_guard) is None
    assert adapter.kept[0].run(lambda: attempt_context.get_attempt_state().model) == "m"
    assert adapter.kept[0].run(lambda: attempt_context.get_attempt_state().provider) == "p"
    with pytest.raises(RuntimeError, match="the attempt has ended"):
        adapter.kept[0].run(req_ctx.validate_upstream_send, adapter)
