"""Unit tests for the adaptive outbound concurrency limiter.

Covers the two halves separately: the AIMD controller and its FIFO waiter queue
in isolation, then the adapter wiring — the part that is easy to get wrong,
since a streaming slot has to survive the whole generation and come back on
every unwind path.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager, contextmanager

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import (
    UpstreamConcurrencyLimiter,
    UpstreamQueueWaitExpired,
    UpstreamSaturated,
    key_fingerprint,
    outcome_status,
    reset_upstream_limiter,
    upstream_slot,
)
from serving.http import AsyncHTTPClient
from serving.utils import context as req_ctx

PROVIDER = "zai"
KEY_A = "sk-aaa"
KEY_B = "sk-bbb"
REMOTE = "https://api.z.ai/v4"
LOCAL = "http://localhost:12003/v1"


def _limiter(**kwargs) -> UpstreamConcurrencyLimiter:
    """Build a limiter with small, explicit tunables (never reads the env)."""
    defaults = {
        "initial_limit": 2,
        "max_limit": 4,
        "probe_success_interval": 3,
        "acquire_timeout": 0.05,
    }
    return UpstreamConcurrencyLimiter(**{**defaults, **kwargs})


def _state(limiter: UpstreamConcurrencyLimiter, key: str = KEY_A) -> dict[str, int]:
    return limiter.snapshot()[(PROVIDER, key_fingerprint(key))]


async def _acquire(limiter: UpstreamConcurrencyLimiter, key: str = KEY_A):
    return await limiter.acquire(PROVIDER, key, base_url=REMOTE)


# ---------------------------------------------------------------- accounting


async def test_release_is_idempotent():
    """A stream can unwind twice; the second release must not free a stranger's slot."""
    limiter = _limiter()
    held = await _acquire(limiter)
    other = await _acquire(limiter)

    held.release(status_code=200)
    held.release(status_code=200)
    held.release()

    assert _state(limiter)["in_flight"] == 1
    assert not held.held
    assert other.held


# ------------------------------------------------------------------- queueing


async def test_waiters_are_served_in_fifo_order():
    limiter = _limiter(initial_limit=1, acquire_timeout=5.0)
    held = await _acquire(limiter)

    order: list[int] = []

    async def contender(index: int) -> None:
        slot = await _acquire(limiter)
        order.append(index)
        slot.release(status_code=200)

    tasks = []
    for index in range(3):
        tasks.append(asyncio.ensure_future(contender(index)))
        # One tick each, so the queue order is the arrival order rather than
        # whatever order the loop happens to start the tasks in.
        await asyncio.sleep(0)

    assert _state(limiter)["waiting"] == 3
    held.release(status_code=200)
    await asyncio.gather(*tasks)

    assert order == [0, 1, 2]


async def test_a_new_request_never_jumps_a_queued_one():
    limiter = _limiter(initial_limit=1, acquire_timeout=5.0)
    held = await _acquire(limiter)

    queued = asyncio.ensure_future(_acquire(limiter))
    await asyncio.sleep(0)

    latecomer = asyncio.ensure_future(_acquire(limiter))
    await asyncio.sleep(0)

    held.release(status_code=200)
    first_served = await queued
    assert first_served.held
    assert not latecomer.done()

    first_served.release(status_code=200)
    (await latecomer).release(status_code=200)


# -------------------------------------------------------------------- timeout


async def test_saturation_error_carries_no_http_status():
    """It must not read as a provider 429 to endpoint health or the key pool."""
    limiter = _limiter(initial_limit=1, acquire_timeout=0.01)
    await _acquire(limiter)

    with pytest.raises(UpstreamSaturated) as excinfo:
        await _acquire(limiter)

    from routing.endpoint_health import _http_status_of

    assert _http_status_of(excinfo.value) is None


async def test_cancelled_waiter_is_removed_and_does_not_hold_a_slot():
    limiter = _limiter(initial_limit=1, acquire_timeout=5.0)
    held = await _acquire(limiter)

    waiting = asyncio.ensure_future(_acquire(limiter))
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert _state(limiter)["waiting"] == 0
    held.release(status_code=200)
    assert _state(limiter)["in_flight"] == 0


# ------------------------------------------------------- dispatch deadlines


@contextmanager
def _queue_deadline(seconds_from_now: float | None):
    """Push the per-dispatch queue deadline the way FixedRouter does."""
    deadline = None if seconds_from_now is None else time.monotonic() + seconds_from_now
    with req_ctx.push(**{req_ctx.UPSTREAM_QUEUE_DEADLINE: deadline}):
        yield


@pytest.mark.parametrize(
    "seconds_from_now",
    [
        pytest.param(60.0, id="deadline-past-the-acquire-timeout-changes-nothing"),
        # FixedRouter pushes None on attempts it cannot offload; that means "no budget".
        pytest.param(None, id="explicit-none-deadline-keeps-the-acquire-timeout"),
    ],
)
async def test_the_acquire_timeout_still_applies(seconds_from_now: float | None):
    limiter = _limiter(initial_limit=1, acquire_timeout=0.02)
    await _acquire(limiter)

    with _queue_deadline(seconds_from_now), pytest.raises(UpstreamSaturated) as excinfo:
        await _acquire(limiter)

    assert not isinstance(excinfo.value, UpstreamQueueWaitExpired)


async def test_a_dispatch_that_may_not_wait_leaves_at_once_whatever_its_deadline():
    """A traffic mirror copy: the None deadline FixedRouter pushes must not make it queue."""
    limiter = _limiter(initial_limit=1, acquire_timeout=5.0)
    held = await _acquire(limiter)

    started = time.monotonic()
    with (
        req_ctx.push(**{req_ctx.UPSTREAM_NO_WAIT: True}),
        _queue_deadline(None),
        pytest.raises(UpstreamQueueWaitExpired),
    ):
        await _acquire(limiter)

    assert time.monotonic() - started < 1.0
    assert _state(limiter)["waiting"] == 0
    held.release(status_code=200)
    # It still takes a slot that is free.
    with req_ctx.push(**{req_ctx.UPSTREAM_NO_WAIT: True}):
        slot = await _acquire(limiter)
    assert _state(limiter)["in_flight"] == 1
    slot.release(status_code=200)


async def test_a_waiter_granted_before_its_deadline_keeps_the_slot():
    limiter = _limiter(initial_limit=1, acquire_timeout=5.0)
    held = await _acquire(limiter)

    async def budgeted():
        with _queue_deadline(1.0):
            return await _acquire(limiter)

    waiting = asyncio.ensure_future(budgeted())
    await asyncio.sleep(0)
    held.release(status_code=200)
    granted = await waiting

    assert granted.held
    assert _state(limiter)["in_flight"] == 1
    granted.release(status_code=200)


# ---------------------------------------------------------- dispatch watches


class _Watch:
    """Records what the limiter tells a dispatch's first-token watch."""

    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[str] = []
        self.fail = fail

    def on_queued(self) -> None:
        self.events.append("queued")
        if self.fail:
            raise RuntimeError("broken watch")

    def on_sent(self) -> None:
        self.events.append("sent")
        if self.fail:
            raise RuntimeError("broken watch")


@contextmanager
def _watched(watch: _Watch):
    with req_ctx.push(**{req_ctx.UPSTREAM_DISPATCH_WATCH: watch}):
        yield


async def test_a_watch_hears_that_a_free_slot_sends_the_request_at_once():
    limiter = _limiter()
    watch = _Watch()

    with _watched(watch):
        slot = await _acquire(limiter)

    assert watch.events == ["sent"]
    slot.release(status_code=200)


async def test_a_broken_watch_never_costs_the_request_its_slot(caplog):
    limiter = _limiter(initial_limit=1, acquire_timeout=5.0)
    held = await _acquire(limiter)
    watch = _Watch(fail=True)

    async def watched():
        with _watched(watch):
            return await _acquire(limiter)

    waiting = asyncio.ensure_future(watched())
    await asyncio.sleep(0)
    held.release(status_code=200)
    granted = await waiting

    assert granted.held
    assert watch.events == ["queued", "sent"]
    assert [r for r in caplog.records if r.getMessage() == "upstream_dispatch_watch_failed"]
    granted.release(status_code=200)


# ----------------------------------------------------------------------- AIMD


async def test_limit_never_falls_below_one():
    limiter = _limiter(initial_limit=2)
    for _ in range(10):
        slot = await _acquire(limiter)
        slot.release(status_code=429)
    assert _state(limiter)["limit"] == 1


async def test_probe_raises_the_limit_every_interval_up_to_max():
    limiter = _limiter(initial_limit=3, max_limit=4, probe_success_interval=3)

    for _ in range(2):
        (await _acquire(limiter)).release(status_code=200)
    assert _state(limiter)["limit"] == 3

    (await _acquire(limiter)).release(status_code=200)
    assert _state(limiter)["limit"] == 4

    # Capped: another full interval cannot push past max_limit.
    for _ in range(3):
        (await _acquire(limiter)).release(status_code=200)
    assert _state(limiter)["limit"] == 4


async def test_429_right_after_a_probe_reverts_it():
    limiter = _limiter(initial_limit=2, max_limit=8, probe_success_interval=2)

    for _ in range(2):
        (await _acquire(limiter)).release(status_code=200)
    assert _state(limiter)["limit"] == 3

    (await _acquire(limiter)).release(status_code=429)
    assert _state(limiter)["limit"] == 2
    # And the probe counter restarts, so the next probe needs a full interval.
    assert _state(limiter)["successes_since_probe"] == 0


async def test_a_429_at_the_maximum_takes_back_no_probe():
    """At ``max_limit`` a due probe raises nothing, so the 429 after it has nothing to revert."""
    limiter = _limiter(initial_limit=4, max_limit=4, probe_success_interval=2)

    for _ in range(2):
        (await _acquire(limiter)).release(status_code=200)
    assert _state(limiter)["probing"] is False

    (await _acquire(limiter)).release(status_code=429)
    [bucket] = limiter._buckets.values()
    assert (bucket.limit, bucket.probe_backoff) == (3, 1)


async def test_exactly_one_hundred_successes_trigger_a_probe_at_the_default():
    """99 is not enough; the 100th 200 is the one that raises the limit."""
    limiter = UpstreamConcurrencyLimiter(initial_limit=8, max_limit=64, acquire_timeout=1.0)

    for _ in range(99):
        (await _acquire(limiter)).release(status_code=200)
    assert _state(limiter)["limit"] == 8
    assert _state(limiter)["successes_since_probe"] == 99

    (await _acquire(limiter)).release(status_code=200)
    assert _state(limiter)["limit"] == 9
    assert _state(limiter)["successes_since_probe"] == 0


async def test_errors_between_successes_do_not_shorten_the_interval():
    limiter = UpstreamConcurrencyLimiter(initial_limit=8, max_limit=64, acquire_timeout=1.0)

    for _ in range(99):
        (await _acquire(limiter)).release(status_code=200)
    for status in (500, 0, 400, 503, 502):
        (await _acquire(limiter)).release(status_code=status)

    assert _state(limiter)["limit"] == 8  # five failures bought nothing
    (await _acquire(limiter)).release(status_code=200)
    assert _state(limiter)["limit"] == 9


async def test_a_probe_wakes_a_waiter_that_now_fits():
    limiter = _limiter(initial_limit=1, max_limit=4, probe_success_interval=1, acquire_timeout=5.0)
    held = await _acquire(limiter)

    waiting = asyncio.ensure_future(_acquire(limiter))
    await asyncio.sleep(0)
    assert not waiting.done()

    # One success trips the probe, taking the limit from 1 to 2 — which is room
    # for the queued request even though the holder released at the same moment
    # and a second request has already arrived.
    held.release(status_code=200)
    granted = await waiting
    assert _state(limiter)["limit"] == 2
    granted.release(status_code=200)


# ------------------------------------------------------------- bucket scoping


def test_fingerprint_never_exposes_the_key():
    fingerprint = key_fingerprint(KEY_A)
    assert len(fingerprint) == 12
    assert KEY_A not in fingerprint
    assert fingerprint != key_fingerprint(KEY_B)
    # Missing and blank credentials share one bucket rather than escaping.
    assert key_fingerprint(None) == key_fingerprint("") == key_fingerprint("   ")


# ------------------------------------------------------------------- bypasses


async def test_local_endpoints_are_never_limited():
    limiter = _limiter(initial_limit=1)
    slots = [await limiter.acquire(PROVIDER, KEY_A, base_url=LOCAL) for _ in range(5)]

    assert limiter.snapshot() == {}
    assert all(not slot.held for slot in slots)
    for slot in slots:
        slot.release(status_code=429)
    assert limiter.snapshot() == {}


@pytest.mark.parametrize("base_url", ["http://host.docker.internal:8004/v1", "http://0.0.0.0:8001"])
async def test_every_local_host_form_is_exempt(base_url: str):
    limiter = _limiter(initial_limit=1)
    for _ in range(3):
        await limiter.acquire(PROVIDER, KEY_A, base_url=base_url)
    assert limiter.snapshot() == {}


async def test_disabled_limiter_admits_everything():
    limiter = _limiter(enabled=False, initial_limit=1)
    slots = [await _acquire(limiter) for _ in range(10)]

    assert limiter.snapshot() == {}
    assert all(not slot.held for slot in slots)


# ------------------------------------------------------------ loop rebinding


# --------------------------------------------------------------- singleton


# ------------------------------------------------------------ adapter wiring


def _adapter(**overrides) -> OpenAICompatAdapter:
    config = ModelConfig(
        id="glm-4.7",
        name="GLM 4.7",
        provider=PROVIDER,
        base_url=REMOTE,
        api_key=KEY_A,
        provider_model_id="glm-4.7",
        processor="default",
        supported_params=["temperature", "max_tokens"],
        **overrides,
    )
    adapter = OpenAICompatAdapter(config)
    # Give the adapter its own HTTP client rather than the process-wide
    # ``AsyncHTTPClient.shared()`` singleton. These tests stub methods on it, and
    # ``monkeypatch.setattr`` on an instance whose attribute really lives on the
    # class restores by writing the old *bound method* back as a permanent
    # instance attribute -- which then shadows any later class-level patch for
    # the rest of the worker process, silently un-stubbing other test files'
    # HTTP mocks. A throwaway client dies with the test instead.
    adapter.http = AsyncHTTPClient()
    return adapter


def _chunk(delta: dict, finish_reason: str | None = None) -> str:
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "glm-4.7",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload)}\n\n"


@pytest.fixture
def installed_limiter():
    """Install a small limiter as the process-wide one for adapter tests."""
    limiter = _limiter(initial_limit=1, acquire_timeout=0.01)
    reset_upstream_limiter(limiter)
    yield limiter
    reset_upstream_limiter()


async def test_stream_releases_the_slot_on_a_mid_stream_error(installed_limiter, monkeypatch):
    adapter = _adapter()

    async def fake_stream_post(*_args, **_kwargs):
        yield _chunk({"role": "assistant"})
        yield _chunk({"content": "partial"})
        raise aiohttp.ClientPayloadError("connection reset mid-stream")

    monkeypatch.setattr(adapter.http, "stream_post", fake_stream_post)

    with pytest.raises(aiohttp.ClientError):
        async for _ in adapter.stream_chat_completion([{"role": "user", "content": "x"}]):
            pass

    assert _state(installed_limiter)["in_flight"] == 0
    # A mid-stream I/O failure is not a 429, so the limit is untouched.
    assert _state(installed_limiter)["limit"] == 1


async def test_stream_releases_the_slot_when_the_client_disconnects(installed_limiter, monkeypatch):
    """Abandoning the generator mid-stream must still hand the slot back."""
    adapter = _adapter()

    async def fake_stream_post(*_args, **_kwargs):
        yield _chunk({"role": "assistant"})
        for _ in range(100):
            yield _chunk({"content": "."})

    monkeypatch.setattr(adapter.http, "stream_post", fake_stream_post)

    stream = adapter.stream_chat_completion([{"role": "user", "content": "x"}])
    await stream.__anext__()
    assert _state(installed_limiter)["in_flight"] == 1

    await stream.aclose()
    assert _state(installed_limiter)["in_flight"] == 0
    # Neutrally, like every cancellation (``outcome_status``): an unfinished
    # generation is no evidence of headroom.
    assert _state(installed_limiter)["successes_since_probe"] == 0


def _queued_at_the_engine(started: asyncio.Event):
    """An upstream that opens its answer with a role delta and then never starts."""

    async def fake_stream_post(*_args, **_kwargs):
        yield _chunk({"role": "assistant"})
        started.set()
        await asyncio.Event().wait()
        yield _chunk({"content": "never"})  # pragma: no cover - never scheduled

    return fake_stream_post


async def _cancel_while_waiting(adapter: OpenAICompatAdapter, started: asyncio.Event) -> None:
    async def consume():
        async for _ in adapter.stream_chat_completion([{"role": "user", "content": "x"}]):
            pass  # pragma: no cover - nothing is ever yielded

    task = asyncio.create_task(consume())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_cancelled_stream_leaves_its_key_as_it_was(installed_limiter, monkeypatch):
    """A pooled key keeps its failure streak through an attempt that never finished."""
    adapter = _adapter(api_keys=[KEY_A, KEY_B])
    assert adapter._key_pool is not None
    keys = adapter._key_pool._keys
    for key in keys:
        key.consecutive_failures = 2
    started = asyncio.Event()
    monkeypatch.setattr(adapter.http, "stream_post", _queued_at_the_engine(started))

    await _cancel_while_waiting(adapter, started)
    assert [key.consecutive_failures for key in keys] == [2, 2]

    # A generation that does finish is the success that clears the streak.
    async def answering(*_args, **_kwargs):
        yield _chunk({"content": "hi"})
        yield _chunk({}, finish_reason="stop")
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(adapter.http, "stream_post", answering)
    [c async for c in adapter.stream_chat_completion([{"role": "user", "content": "x"}])]
    assert sorted(key.consecutive_failures for key in keys) == [0, 2]


async def test_non_streaming_post_releases_on_success_and_on_429(installed_limiter, monkeypatch):
    adapter = _adapter()
    limiter_state: list[int] = []

    async def ok(**_kwargs):
        limiter_state.append(_state(installed_limiter)["in_flight"])
        return {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(adapter.http, "json_post", ok)
    await adapter.chat_completion([{"role": "user", "content": "x"}])
    assert limiter_state == [1]
    assert _state(installed_limiter)["in_flight"] == 0

    async def rate_limited(**_kwargs):
        raise aiohttp.ClientResponseError(
            request_info=None, history=(), status=429, message="rate limited"
        )

    monkeypatch.setattr(adapter.http, "json_post", rate_limited)
    with pytest.raises(aiohttp.ClientResponseError):
        await adapter.chat_completion([{"role": "user", "content": "x"}])
    assert _state(installed_limiter)["in_flight"] == 0


# The ``async with`` guard is how anthropic/claude/gemini hold their slot, so
# its unwind paths are worth pinning independently of any one adapter.


async def test_slot_guard_releases_across_a_whole_generator(installed_limiter):
    async def produce():
        async with upstream_slot(PROVIDER, KEY_A, base_url=REMOTE):
            for index in range(3):
                yield index

    seen = []
    async for index in produce():
        seen.append(index)
        assert _state(installed_limiter)["in_flight"] == 1

    assert seen == [0, 1, 2]
    assert _state(installed_limiter)["in_flight"] == 0
    assert _state(installed_limiter)["successes_since_probe"] == 1


async def test_slot_guard_releases_when_its_generator_is_closed_mid_stream(installed_limiter):
    async def produce():
        async with upstream_slot(PROVIDER, KEY_A, base_url=REMOTE):
            for index in range(100):
                yield index

    gen = produce()
    await gen.__anext__()
    assert _state(installed_limiter)["in_flight"] == 1

    await gen.aclose()
    assert _state(installed_limiter)["in_flight"] == 0
    # A generator close says nothing about the concurrency level: neutral.
    assert _state(installed_limiter)["successes_since_probe"] == 0


async def test_slot_guard_feeds_a_429_to_the_controller(installed_limiter):
    limiter = installed_limiter
    (await _acquire(limiter)).release(status_code=200)  # seed the bucket
    assert _state(limiter)["limit"] == 1

    with pytest.raises(aiohttp.ClientResponseError):
        async with upstream_slot(PROVIDER, KEY_A, base_url=REMOTE):
            raise aiohttp.ClientResponseError(
                request_info=None, history=(), status=429, message="rate limited"
            )

    assert _state(limiter)["in_flight"] == 0
    assert _state(limiter)["limit"] == 1  # floor
    assert _state(limiter)["successes_since_probe"] == 0


# Some providers refuse the surplus with a 403 that says so. The limiter has to
# learn from it as from a 429, and nothing else may (#2172).

_CONCURRENCY_403 = (
    '{"error":{"message":"You\'ve reached your concurrent request limit. Please wait for your '
    'ongoing requests to finish and try again.","type":"access_terminated_error"}}'
)

_TERMINATED_403 = (
    '{"error":{"message":"Your account has been terminated.","type":"access_terminated_error"}}'
)

# A moderation refusal that quotes the prompt it refused.
_FLAGGED_403 = (
    '{"error":{"code":403,"message":"Your input was flagged",'
    '"metadata":{"flagged_input":"test a limit of 5000 concurrent requests"}}}'
)


def _refusal(status: int, body: str | None, message: str = "Forbidden"):
    error = aiohttp.ClientResponseError(
        request_info=None, history=(), status=status, message=message
    )
    if body is not None:
        error.error_body = body
    return error


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (_refusal(403, _CONCURRENCY_403), 429),
        (_refusal(403, '{"error": {"code": "concurrency_limit_exceeded"}}'), 429),
        (_refusal(403, "Too many concurrent requests"), 429),
        (_refusal(403, '{"error": {"code": "too_many_concurrent_requests"}}'), 429),
        (_refusal(403, '{"error": {"code": "account_concurrency_limit_exceeded"}}'), 429),
        (_refusal(403, "Maximum number of concurrent requests reached"), 429),
        (_refusal(403, "You are over your limit of 5 concurrent requests"), 429),
        (_refusal(403, "The number of concurrent requests exceeds your plan's limit"), 429),
        (_refusal(403, '{"error": {"type": "ConcurrencyLimitExceeded"}}'), 429),
        (_refusal(403, '{"error": "Maximum concurrency exceeded"}'), 429),
        # An answer with no readable body still has its message.
        (_refusal(403, None, message=_CONCURRENCY_403), 429),
        # Every other 403 says nothing about concurrency.
        (_refusal(403, '{"error": {"message": "This API key has been disabled"}}'), 403),
        (_refusal(403, '{"error": {"message": "Blocked by our content policy"}}'), 403),
        (_refusal(403, '{"error": {"message": "Your spending limit was reached"}}'), 403),
        (_refusal(403, '{"error": {"message": "Rate limit reached: 60 requests/minute"}}'), 403),
        (_refusal(403, '{"error": {"message": "You may not use this model"}}'), 403),
        (_refusal(403, "This model is limited to plans with concurrent requests"), 403),
        # Words about concurrency that are not the refusal's own.
        (_refusal(403, _FLAGGED_403), 403),
        (_refusal(403, "Invalid key. See https://example.com/concurrency-limits"), 403),
        (_refusal(403, '{"max_concurrent_requests": 5, "error": "Account suspended"}'), 403),
        # The type the concurrency refusal above came with, for a closed account.
        (_refusal(403, _TERMINATED_403), 403),
        (_refusal(403, None), 403),
        # Only a 403 is reinterpreted.
        (_refusal(400, _CONCURRENCY_403), 400),
        (_refusal(503, _CONCURRENCY_403), 503),
    ],
)
def test_a_403_naming_a_concurrency_limit_is_a_429_to_the_limiter(error, expected):
    assert outcome_status(error) == expected


@pytest.mark.parametrize(
    ("error", "limit"),
    [
        ({"message": "You've reached your concurrent request limit"}, 1),
        ({"message": "Forbidden", "type": "concurrency_limit_exceeded"}, 1),
        ({"message": "Blocked by our content policy"}, 2),
    ],
)
async def test_a_concurrency_403_frame_inside_a_stream_shrinks_the_limit(
    monkeypatch, installed_limiter, error, limit
):
    limiter = _limiter()
    reset_upstream_limiter(limiter)
    adapter = _adapter(api_keys=[KEY_A])
    told = _statuses_told_to_the_key_pool(monkeypatch, adapter)

    async def answer_then_refuse(**_kwargs):
        yield _chunk({"content": "partial"})
        yield f"data: {json.dumps({'error': {**error, 'code': 403}})}\n\n"

    monkeypatch.setattr(adapter.http, "stream_post", answer_then_refuse)
    with pytest.raises(aiohttp.ClientError) as caught:
        async for _ in adapter.stream_chat_completion([{"role": "user", "content": "x"}]):
            pass

    assert caught.value.status == 403
    assert _state(limiter)["in_flight"] == 0
    assert _state(limiter)["limit"] == limit
    assert told == [403]


def _statuses_told_to_the_key_pool(monkeypatch, adapter: OpenAICompatAdapter) -> list[int | None]:
    told: list[int | None] = []
    release = adapter._key_pool.release

    def record(lease, *, status_code, **kwargs):
        told.append(status_code)
        return release(lease, status_code=status_code, **kwargs)

    monkeypatch.setattr(adapter._key_pool, "release", record)
    return told


@asynccontextmanager
async def _provider_answering(answers: dict[str, tuple[int, str]]):
    """Serve each key's (status, body) over HTTP; yield the base URL and the keys asked with."""
    asked: list[str] = []

    async def answer(request: web.Request) -> web.Response:
        key = request.headers.get("x-api-key") or request.headers["Authorization"].split()[-1]
        asked.append(key)
        status, body = answers[key]
        return web.Response(status=status, text=body, content_type="application/json")

    app = web.Application()
    app.router.add_post("/{path:.*}", answer)
    async with TestServer(app) as server:
        yield str(server.make_url("/v1")), asked


@pytest.mark.parametrize(
    ("status", "body", "limit"),
    [
        (429, '{"error": {"message": "slow down"}}', 1),
        (403, _CONCURRENCY_403, 1),
        (403, _TERMINATED_403, 2),
        (403, '{"error": {"message": "Invalid API key"}}', 2),
        (403, '{"error": {"message": "You may not use this model"}}', 2),
    ],
    ids=["429", "concurrency-403", "closed-account", "bad-key", "blocked-model"],
)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("surface", ["chat", "pooled_chat", "messages"])
async def test_only_a_403_naming_concurrency_shrinks_the_limit_over_http(
    monkeypatch, installed_limiter, surface, stream, status, body, limit
):
    """The provider's answer as it really arrives; the caller gets it unchanged."""
    limiter = _limiter()
    reset_upstream_limiter(limiter)
    client = AsyncHTTPClient()
    monkeypatch.setattr(AsyncHTTPClient, "_shared", client)
    messages = [{"role": "user", "content": "x"}]
    async with _provider_answering({KEY_A: (status, body)}) as (base_url, _):
        config = ModelConfig(
            id="glm-4.7",
            name="GLM 4.7",
            provider=PROVIDER,
            base_url=base_url,
            api_key=KEY_A,
            provider_model_id="glm-4.7",
            processor="default",
            supported_params=["max_tokens"],
            deployment_type="provider_api",  # the stub is on loopback, like a proxy
            **({"api_keys": [KEY_A]} if surface == "pooled_chat" else {}),
        )
        request = {"model": "glm-4.7", "max_tokens": 8, "messages": messages}
        with pytest.raises(aiohttp.ClientResponseError) as caught:
            if surface == "messages":
                native = AnthropicAdapter(config)
                if stream:
                    [chunk async for chunk in native.stream_messages(request, request_id="r")]
                else:
                    await native.messages(request, request_id="r")
            elif stream:
                adapter = OpenAICompatAdapter(config)
                [chunk async for chunk in adapter.stream_chat_completion(messages)]
            else:
                await OpenAICompatAdapter(config).chat_completion(messages)
        await client.close()

    assert caught.value.status == status
    assert _state(limiter)["in_flight"] == 0
    assert _state(limiter)["limit"] == limit


@pytest.mark.parametrize("refusal", [(429, "{}"), (403, _CONCURRENCY_403)])
@pytest.mark.parametrize("stream", [False, True])
async def test_a_concurrency_403_moves_the_request_to_another_key_as_a_429_does(
    monkeypatch, installed_limiter, stream, refusal
):
    limiter = _limiter()
    reset_upstream_limiter(limiter)
    done = json.dumps(
        {"choices": [{"index": 0, "message": {"content": "ok"}, "finish_reason": "stop"}]}
    )
    served = _chunk({"content": "ok"}, "stop") + "data: [DONE]\n\n" if stream else done
    async with _provider_answering({KEY_A: refusal, KEY_B: (200, served)}) as (base_url, asked):
        adapter = _adapter(api_keys=[KEY_A, KEY_B], deployment_type="provider_api")
        adapter.config.base_url = base_url
        told = _statuses_told_to_the_key_pool(monkeypatch, adapter)
        messages = [{"role": "user", "content": "x"}]
        # Two requests, so that one of them starts on the key that refuses.
        for _ in range(2):
            if stream:
                assert [c async for c in adapter.stream_chat_completion(messages)]
            else:
                await adapter.chat_completion(messages)
        await adapter.http.close()

    assert asked.count(KEY_A) >= 1
    # The pool hears what the provider said, not what the limiter makes of it.
    assert set(told) == {refusal[0], 200}
    assert asked.count(KEY_B) == 2
    assert _state(limiter, KEY_A)["limit"] == 2 - asked.count(KEY_A)
    assert _state(limiter, KEY_B)["limit"] == 2


async def test_saturation_does_not_count_against_endpoint_health():
    """Admission control this gateway imposed must not open the endpoint's circuit."""
    from routing.endpoint_health import EndpointHealthRegistry

    registry = EndpointHealthRegistry()
    endpoint_id = "glm-4.7:zai-api"
    for _ in range(10):
        registry.record_failure(
            endpoint_id,
            reason="chat_exception",
            exc=UpstreamSaturated("no slot"),
        )

    assert registry.allow_request(endpoint_id)


async def test_waiter_queue_cancels_in_linear_time_and_preserves_fifo():
    """Mid-queue cancellations must stay O(1) per waiter and preserve FIFO order."""
    from collections import OrderedDict

    from routing.routewise.router import _ProbeConcurrencyGate
    from serving.adapters.upstream_limiter import _Bucket, _EngineGate, _WaiterQueue

    loop = asyncio.get_running_loop()
    bucket = _Bucket(
        provider=PROVIDER,
        fingerprint="fp",
        limit=1,
        max_limit=1,
        probe_success_interval=10,
        in_flight=1,
        loop=loop,
    )
    assert isinstance(bucket.waiters, _WaiterQueue)
    waiters = [loop.create_future() for _ in range(5000)]
    for w in waiters:
        bucket.waiters.append(w)

    # Abandon every odd waiter from tail to head (worst case for linear deque.remove).
    for i in range(len(waiters) - 1, 0, -2):
        waiters[i].cancel()
        bucket.abandon(waiters[i])

    assert len(bucket.waiters) == 2500

    # Surviving even waiters wake in strict FIFO order.
    woken: list[int] = []
    for idx in range(0, 20, 2):
        bucket.complete(200)
        assert waiters[idx].done() and not waiters[idx].cancelled()
        woken.append(idx)
    assert woken == list(range(0, 20, 2))
    assert not waiters[20].done()

    # _EngineGate uses the same O(1) waiter queue.
    gate = _EngineGate(address="http://local:12003", limit=1, pending=1, loop=loop)
    assert isinstance(gate.waiters, _WaiterQueue)
    g_waiters = [loop.create_future() for _ in range(3)]
    for w in g_waiters:
        gate.waiters.append(w)
    g_waiters[1].cancel()
    gate.abandon(g_waiters[1])
    gate.give_back(gate.epoch)
    assert g_waiters[0].done() and not g_waiters[2].done()
    gate.give_back(gate.epoch)
    assert g_waiters[2].done()

    # _ProbeConcurrencyGate uses OrderedDict for O(1) mid-queue cancel and preserves FIFO.
    gate_probe = _ProbeConcurrencyGate()
    assert isinstance(gate_probe._waiters, OrderedDict)
    order: list[int] = []
    release_first = asyncio.Event()

    async def hold_slot(idx: int, *, wait_event: asyncio.Event | None = None) -> None:
        async with gate_probe.slot():
            order.append(idx)
            if wait_event is not None:
                await wait_event.wait()

    t0 = asyncio.create_task(hold_slot(0, wait_event=release_first))
    await asyncio.sleep(0)
    t1 = asyncio.create_task(hold_slot(1))
    t2 = asyncio.create_task(hold_slot(2))
    t3 = asyncio.create_task(hold_slot(3))
    await asyncio.sleep(0)

    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2
    release_first.set()
    await asyncio.gather(t0, t1, t3)
    assert order == [0, 1, 3]
    assert gate_probe.active == 0
