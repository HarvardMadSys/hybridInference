"""Unit tests for the engine hold: the gateway's queue in front of a local engine.

A dispatch that carries an ``EngineHold`` is sent to its local engine only while
fewer than the hold's limit of that engine's held dispatches have gone without a
first token, and waits in the limiter otherwise. These cover the line itself, how
a wait ends (a place, a deadline, the acquire timeout, a cancellation), and the
adapter wiring that gives a place up at the engine's first output.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import contextmanager

import pytest

from serving.adapters.base import DeploymentType, ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import (
    EngineHold,
    UpstreamConcurrencyLimiter,
    UpstreamQueueWaitExpired,
    _EngineGate,
    reset_upstream_limiter,
)
from serving.http import AsyncHTTPClient
from serving.utils import context as req_ctx

PROVIDER = "vllm"
KEY = "EMPTY"
ENGINE = "http://localhost:18003/v1"
ENGINE_ADDRESS = "localhost:18003"
REMOTE = "https://api.example.com/v1"
LAN_ENGINE = "http://10.0.0.5:8000/v1"
LAN_ENGINE_ADDRESS = "10.0.0.5:8000"


def _limiter(**kwargs) -> UpstreamConcurrencyLimiter:
    """Build a limiter with small, explicit tunables (never reads the env)."""
    defaults = {"initial_limit": 2, "max_limit": 4, "acquire_timeout": 5.0}
    return UpstreamConcurrencyLimiter(**{**defaults, **kwargs})


@contextmanager
def _held(hold: EngineHold | None, *, deadline_in: float | None = None):
    """Push a dispatch's hold, and optionally its queue deadline, as FixedRouter does."""
    deadline = None if deadline_in is None else time.monotonic() + deadline_in
    with req_ctx.push(
        **{req_ctx.UPSTREAM_ENGINE_HOLD: hold, req_ctx.UPSTREAM_QUEUE_DEADLINE: deadline}
    ):
        yield


async def _send(
    limiter: UpstreamConcurrencyLimiter,
    hold: EngineHold | None,
    *,
    base_url: str = ENGINE,
    deadline_in: float | None = None,
    deployment_type: DeploymentType = "auto",
):
    with _held(hold, deadline_in=deadline_in):
        return await limiter.acquire(
            PROVIDER, KEY, base_url=base_url, deployment_type=deployment_type
        )


def _line(limiter: UpstreamConcurrencyLimiter, address: str = ENGINE_ADDRESS) -> dict[str, int]:
    gate = limiter._gates[address]
    return {"pending": gate.pending, "waiting": len(gate.waiters)}


async def _settle() -> None:
    """Let woken waiters resume."""
    for _ in range(3):
        await asyncio.sleep(0)


# ------------------------------------------------------------------ the line


async def test_a_dispatch_past_the_limit_waits_for_a_first_token():
    limiter = _limiter()
    first_hold = EngineHold(1)
    first = await _send(limiter, first_hold)

    second = asyncio.ensure_future(_send(limiter, EngineHold(1)))
    await _settle()
    assert not second.done()
    assert _line(limiter) == {"pending": 1, "waiting": 1}

    first_hold.on_first_token()
    await _settle()

    assert second.done()
    assert _line(limiter) == {"pending": 1, "waiting": 0}
    # The first stream is still open; ending it gives nothing back a second time.
    first.release(status_code=200)
    assert _line(limiter) == {"pending": 1, "waiting": 0}
    (await second).release(status_code=200)
    assert _line(limiter) == {"pending": 0, "waiting": 0}


async def test_held_dispatches_go_in_arrival_order():
    limiter = _limiter()
    hold = EngineHold(1)
    await _send(limiter, hold)
    order: list[str] = []
    holds = {name: EngineHold(1) for name in ("a", "b", "c")}

    async def send(name: str) -> None:
        await _send(limiter, holds[name])
        order.append(name)

    tasks = []
    for name in ("a", "b", "c"):
        tasks.append(asyncio.ensure_future(send(name)))
        await _settle()

    hold.on_first_token()
    await _settle()
    holds["a"].on_first_token()
    await _settle()
    holds["b"].on_first_token()
    await _settle()

    assert order == ["a", "b", "c"]
    await asyncio.gather(*tasks)


async def test_a_new_dispatch_never_jumps_a_held_one():
    limiter = _limiter()
    ahead = EngineHold(1)
    await _send(limiter, ahead)
    waiting = asyncio.ensure_future(_send(limiter, EngineHold(1)))
    await _settle()

    # The place frees and the new arrival comes in the same tick: the one that
    # was already waiting gets it.
    ahead.on_first_token()
    late = asyncio.ensure_future(_send(limiter, EngineHold(1)))
    await _settle()

    assert waiting.done()
    assert not late.done()
    assert _line(limiter) == {"pending": 1, "waiting": 1}
    late.cancel()


def test_a_waiter_that_gave_up_in_the_same_tick_holds_nobody_back():
    """Its task has not yet left the line; the room it gave up is still room."""

    async def arrive() -> bool:
        gate = _EngineGate(address=ENGINE_ADDRESS)
        gate.rebind_loop(asyncio.get_running_loop())
        gone: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        gone.cancel()
        gate.waiters.append(gone)
        return gate.admits(1)

    assert asyncio.run(arrive()) is True


async def test_a_place_is_given_up_only_once():
    limiter = _limiter()
    hold = EngineHold(2)
    slot = await _send(limiter, hold)
    other = await _send(limiter, EngineHold(2))
    assert _line(limiter)["pending"] == 2

    hold.on_first_token()
    hold.on_first_token()
    slot.release(status_code=200)
    slot.release(status_code=200)

    assert _line(limiter)["pending"] == 1
    other.release(status_code=200)
    assert _line(limiter)["pending"] == 0


async def test_a_remote_endpoint_is_never_held():
    """A hold is for an engine's own queue; a remote endpoint has the AIMD limit."""
    limiter = _limiter(initial_limit=1)

    slot = await _send(limiter, EngineHold(1), base_url=REMOTE)

    assert limiter._gates == {}
    assert len(limiter.snapshot()) == 1
    slot.release(status_code=200)


def test_a_hold_limit_is_a_whole_number_of_at_least_one():
    for bad in (0, -1, True, 1.5, "2", None):
        with pytest.raises(ValueError, match="at least 1"):
            EngineHold(bad)  # type: ignore[arg-type]
    assert EngineHold(3).limit == 3


# ------------------------------------------------------------ ending a wait


async def test_a_held_dispatch_waits_out_a_deadline_past_the_acquire_timeout():
    """The hold replaces the engine's own queue, where the wait was the whole wait."""
    limiter = _limiter(acquire_timeout=0.02)
    await _send(limiter, EngineHold(1))

    started = time.monotonic()
    with pytest.raises(UpstreamQueueWaitExpired):
        await _send(limiter, EngineHold(1), deadline_in=0.15)

    assert time.monotonic() - started >= 0.14


async def test_a_held_dispatch_with_nowhere_else_to_go_is_sent_after_the_acquire_timeout(caplog):
    limiter = _limiter(acquire_timeout=0.05)
    await _send(limiter, EngineHold(1))

    started = time.monotonic()
    with caplog.at_level(logging.WARNING):
        slot = await _send(limiter, EngineHold(1))

    assert time.monotonic() - started >= 0.04
    assert slot.held
    # Over the limit: the engine queues it, as it would with no hold.
    assert _line(limiter) == {"pending": 2, "waiting": 0}
    assert [r for r in caplog.records if r.getMessage() == "engine_hold_overflowed"]
    slot.release(status_code=200)
    assert _line(limiter)["pending"] == 1


async def test_a_dispatch_that_may_not_wait_leaves_the_line_at_once():
    """A traffic mirror copy neither waits for a place nor is sent over the limit."""
    limiter = _limiter()
    await _send(limiter, EngineHold(1))

    started = time.monotonic()
    with req_ctx.push(**{req_ctx.UPSTREAM_NO_WAIT: True}), pytest.raises(UpstreamQueueWaitExpired):
        await _send(limiter, EngineHold(1))

    assert time.monotonic() - started < 1.0
    assert _line(limiter) == {"pending": 1, "waiting": 0}


def test_a_place_granted_as_its_waiter_gave_up_goes_back():
    """The grant and the timeout can land in the same tick; the place must not leak."""

    async def race() -> dict[str, int]:
        gate = _EngineGate(address=ENGINE_ADDRESS)
        gate.rebind_loop(asyncio.get_running_loop())
        gate.grant()
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        gate.waiters.append(waiter)
        gate.give_back(gate.epoch)  # the engine answers: the waiter is granted
        assert waiter.done() and gate.pending == 1
        gate.abandon(waiter)  # ...but its wait had already run out
        return {"pending": gate.pending, "waiting": len(gate.waiters)}

    assert asyncio.run(race()) == {"pending": 0, "waiting": 0}


def test_a_line_outliving_its_event_loop_starts_over():
    """Places taken on a loop that is gone can never be given back; drop them."""
    limiter = _limiter()
    stale: list[object] = []

    async def take_and_abandon() -> None:
        stale.append(await _send(limiter, EngineHold(1)))  # deliberately never released

    asyncio.run(take_and_abandon())
    assert _line(limiter)["pending"] == 1

    async def use_fresh_loop() -> dict[str, int]:
        slot = await _send(limiter, EngineHold(1))
        # A place from the old loop, given back now, is not taken off this count.
        stale[0].release(status_code=200)  # type: ignore[attr-defined]
        line = _line(limiter)
        slot.release(status_code=200)
        return line

    assert asyncio.run(use_fresh_loop()) == {"pending": 1, "waiting": 0}


# ------------------------------------------------------------ adapter wiring


def _chunk(delta: dict, finish_reason: str | None = None) -> str:
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "local-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload)}\n\n"


def _local_adapter(
    *, base_url: str = ENGINE, deployment_type: DeploymentType = "auto"
) -> OpenAICompatAdapter:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="local-model",
            name="Local model",
            provider=PROVIDER,
            base_url=base_url,
            deployment_type=deployment_type,
            api_key=KEY,
            provider_model_id="local-model",
            processor="default",
            supported_params=["temperature", "max_tokens"],
        )
    )
    # Its own client, so the stub below dies with the test (see test_upstream_limiter).
    adapter.http = AsyncHTTPClient()
    return adapter


@pytest.fixture
def installed_limiter():
    limiter = _limiter()
    reset_upstream_limiter(limiter)
    yield limiter
    reset_upstream_limiter()


@pytest.mark.parametrize(
    ("base_url", "deployment_type", "address"),
    [
        (ENGINE, "auto", ENGINE_ADDRESS),
        ("http://inference.svc:8000/v1", "self_hosted", "inference.svc:8000"),
    ],
)
async def test_an_engines_first_output_gives_the_place_up_mid_stream(
    installed_limiter, monkeypatch, base_url, deployment_type, address
):
    adapter = _local_adapter(base_url=base_url, deployment_type=deployment_type)
    rest = asyncio.Event()

    async def fake_stream_post(*_args, **_kwargs):
        yield _chunk({"role": "assistant"})
        yield _chunk({"content": "hel"})
        await rest.wait()
        yield _chunk({"content": "lo"}, finish_reason="stop")
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(adapter.http, "stream_post", fake_stream_post)
    hold = EngineHold(1)
    seen: list[dict[str, int]] = []

    async def consume() -> None:
        with _held(hold):
            async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}]):
                if (
                    isinstance(chunk, dict)
                    and chunk.get("choices")
                    and (chunk["choices"][0].get("delta") or {}).get("content") == "hel"
                ):
                    seen.append(dict(_line(installed_limiter, address)))
                    rest.set()

    await consume()

    # The place was free while the stream was still being generated...
    assert seen == [{"pending": 0, "waiting": 0}]
    # ...and ending the stream gave nothing back a second time.
    assert _line(installed_limiter, address) == {"pending": 0, "waiting": 0}


async def test_self_hosted_lan_queue_releases_cancelled_waiter_and_first_token():
    limiter = _limiter()
    first_hold = EngineHold(1)
    first = await _send(limiter, first_hold, base_url=LAN_ENGINE, deployment_type="self_hosted")
    leaving = asyncio.ensure_future(
        _send(limiter, EngineHold(1), base_url=LAN_ENGINE, deployment_type="self_hosted")
    )
    behind = asyncio.ensure_future(
        _send(limiter, EngineHold(1), base_url=LAN_ENGINE, deployment_type="self_hosted")
    )
    await _settle()
    assert _line(limiter, LAN_ENGINE_ADDRESS) == {"pending": 1, "waiting": 2}
    assert limiter.snapshot() == {}

    leaving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaving
    assert _line(limiter, LAN_ENGINE_ADDRESS) == {"pending": 1, "waiting": 1}

    first_hold.on_first_token()
    second = await behind
    first.release(status_code=200)
    assert _line(limiter, LAN_ENGINE_ADDRESS) == {"pending": 1, "waiting": 0}
    second.release(status_code=200)
    assert _line(limiter, LAN_ENGINE_ADDRESS) == {"pending": 0, "waiting": 0}


async def test_cancelled_self_hosted_stream_releases_engine_before_first_output(
    installed_limiter, monkeypatch
):
    adapter = _local_adapter(base_url=LAN_ENGINE, deployment_type="self_hosted")
    entered = asyncio.Event()
    stalled = asyncio.Event()

    async def fake_stream_post(*_args, **_kwargs):
        entered.set()
        await stalled.wait()
        yield _chunk({"content": "unused"})

    monkeypatch.setattr(adapter.http, "stream_post", fake_stream_post)

    async def consume():
        with _held(EngineHold(1)):
            async for _ in adapter.stream_chat_completion([{"role": "user", "content": "hi"}]):
                pass

    stream = asyncio.ensure_future(consume())
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert _line(installed_limiter, LAN_ENGINE_ADDRESS) == {"pending": 1, "waiting": 0}
    finally:
        stream.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stream
    assert _line(installed_limiter, LAN_ENGINE_ADDRESS) == {"pending": 0, "waiting": 0}
