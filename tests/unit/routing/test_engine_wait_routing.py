"""The engine wait in FixedRouter (``routing.engine_wait``).

The fake engines here take an outbound slot from the process-wide limiter the way
the real adapters do, so the limiter's reports reach the router's first-token
watch. Most are local endpoints, which the limiter exempts -- the case the
feature exists for: a vLLM or SGLang server queues internally, where the gateway
cannot see it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any

import pytest

from routing import offload, prefill_load, routers as routers_module
from routing.engine_wait import FirstTokenWatch
from routing.offload import (
    OFFLOAD_ENGINE_WAIT,
    OFFLOAD_MAX_WAIT_SECONDS,
    OFFLOAD_QUEUE_WAIT,
    OffloadPolicy,
)
from routing.prefill_load import (
    conversation_fingerprint,
    estimate_prefill_tokens,
    prompt_anchor,
)
from routing.protocols import RoutingRequestOptions
from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import (
    UpstreamConcurrencyLimiter,
    reset_upstream_limiter,
    upstream_slot,
)
from serving.http import AsyncHTTPClient
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

MODEL = "m"
MESSAGES = [{"role": "user", "content": "hi"}]
KEY = "shared-key"

#: The first-token wait is enforced with ``asyncio.timeout`` (Python 3.11+).
needs_timeout = pytest.mark.skipif(
    not hasattr(asyncio, "timeout"), reason="the first-token wait needs asyncio.timeout"
)


class _Engine(BaseAdapter):
    """An upstream that sends its first token only once ``gate`` is set.

    Sends a role-only delta first when ``prelude`` is on, as vLLM and SGLang do.
    Records every call's first-token watch, and every stream that was cancelled
    while it waited -- which is what aborts a request at a real engine.
    """

    def __init__(
        self,
        provider: str,
        *,
        route_id: str | None = None,
        answered: bool = False,
        delay: float | None = None,
        prelude: bool = True,
        local: bool = True,
        fail_with: BaseException | None = None,
    ) -> None:
        base_url = "http://localhost:8000/v1" if local else f"https://{provider}.example/v1"
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider=provider,
                base_url=base_url,
                endpoint_id=f"{MODEL}:{provider}-api",
                route_metadata={"route_id": route_id} if route_id else {},
            )
        )
        self.gate = asyncio.Event()
        if answered:
            self.gate.set()
        self.delay = delay
        self.prelude = prelude
        self.fail_with = fail_with
        self.calls = 0
        self.cancelled = 0
        self.watches: list[Any] = []

    def _record(self) -> None:
        self.calls += 1
        # Every attempt is pushed the router's dispatch report; the first-token
        # watch, when the attempt has one, rides on it.
        report = req_ctx.get().get(req_ctx.UPSTREAM_DISPATCH_WATCH)
        self.watches.append(report.watch)

    async def _first_token(self) -> None:
        if self.delay is not None:
            await asyncio.sleep(self.delay)
        await self.gate.wait()

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        self._record()
        async with upstream_slot(self.config.provider, KEY, base_url=self.config.base_url):
            if self.fail_with is not None:
                raise self.fail_with
            await self._first_token()
            return self.format_response(content=self.config.provider, model=MODEL)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[str, None]:
        self._record()
        async with upstream_slot(self.config.provider, KEY, base_url=self.config.base_url):
            if self.fail_with is not None:
                raise self.fail_with
            if self.prelude:
                yield _chunk({"role": "assistant"})
            try:
                await self._first_token()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
            yield _chunk({"content": self.config.provider})


def _chunk(delta: dict[str, str], finish_reason: str | None = None) -> str:
    payload = {
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload)}\n\n"


class _Policies:
    def __init__(self, policies: dict[str, OffloadPolicy]) -> None:
        self.policies = policies

    def get_offload_policy(self, model_id: str) -> OffloadPolicy | None:
        return self.policies.get(model_id)


def _router(
    routes: list[tuple[BaseAdapter, float]],
    policy: OffloadPolicy | None = None,
) -> FixedRouter:
    router = FixedRouter(offload_policy_resolver=_Policies({MODEL: policy} if policy else {}))
    router.register_route(MODEL, routes)
    return router


def _policy(wait_seconds: float = 0.05) -> OffloadPolicy:
    return OffloadPolicy(route_id="offload", wait_seconds=wait_seconds)


@pytest.fixture(autouse=True)
def _limiter():
    """A fresh process-wide limiter with room to spare, so no test queues by accident."""
    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=8, max_limit=8, acquire_timeout=10.0)
    )
    yield
    reset_upstream_limiter()


@pytest.fixture(autouse=True)
def _extension_on(monkeypatch):
    """Turn the engine-wait extension on: it is what this module tests.

    The extension ships dark -- it is off until an operator has staging
    evidence for it -- so the module turns it on explicitly.
    """
    from routing import offload

    monkeypatch.setattr(offload, "OFFLOAD_ENGINE_WAIT_EXTENSION", True)


@pytest.fixture(autouse=True)
def _first_draw_wins(monkeypatch):
    """Make the weighted draw pick the first candidate, so the primary is known."""
    monkeypatch.setattr("random.random", lambda: 0.0)


async def _collect(stream) -> list[str]:
    return [chunk async for chunk in stream]


def _payloads(chunks: list[str]) -> list[dict[str, Any]]:
    return [
        json.loads(chunk.removeprefix("data: ").strip())
        for chunk in chunks
        if chunk.strip() != "data: [DONE]"
    ]


def _content(chunks: list[str]) -> str:
    return "".join(
        (choice.get("delta") or {}).get("content") or ""
        for payload in _payloads(chunks)
        for choice in payload.get("choices") or []
    )


def _roles(chunks: list[str]) -> list[str]:
    return [
        choice["delta"]["role"]
        for payload in _payloads(chunks)
        for choice in payload.get("choices") or []
        if "role" in (choice.get("delta") or {})
    ]


def _routing(chunks: list[str]) -> list[dict[str, Any]]:
    return [payload["_routing"] for payload in _payloads(chunks) if "_routing" in payload]


# ------------------------------------------------------ the first-token wait


async def test_a_stream_with_no_first_token_is_cancelled_and_offloaded():
    engine = _Engine("engine")
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.05))

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _content(chunks) == "reserved"
    # The engine's role-only delta was held back, so it never reached the client.
    assert _roles(chunks) == []
    first_attempt, offload_attempt = _routing(chunks)
    assert "offload" not in first_attempt
    assert offload_attempt["offload"] == OFFLOAD_ENGINE_WAIT
    assert offload_attempt["fallback"] is True
    (failure,) = offload_attempt["failed_attempts"]
    assert failure["error_type"] == "EngineWaitExpired"
    assert failure["endpoint_id"] == "m:engine-api"
    # Closing the stream is what aborts the request at a real engine.
    assert engine.cancelled == 1
    # A busy engine is not a broken one: the circuit is untouched.
    assert router.endpoint_health_registry.allow_request("m:engine-api")


async def test_a_first_token_in_time_goes_out_with_what_came_before_it():
    engine = _Engine("engine", answered=True, delay=0.01)
    reserved = _Engine("reserved", route_id="offload", answered=True)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=1.0))

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _roles(chunks) == ["assistant"]
    assert _content(chunks) == "engine"
    assert [block.get("offload") for block in _routing(chunks)] == [None]
    assert reserved.calls == 0


async def test_only_streaming_attempts_on_other_routes_are_watched():
    engine = _Engine("engine")
    reserved = _Engine("reserved", route_id="offload", answered=True)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.05))

    await _collect(router.stream_chat_completion(MODEL, MESSAGES))
    engine.gate.set()
    await router.chat_completion(MODEL, MESSAGES)

    stream_watch, non_stream_watch = engine.watches
    assert isinstance(stream_watch, FirstTokenWatch)
    assert stream_watch.wait_seconds == 0.05
    # A non-stream has no first token to watch, and the offload attempt that
    # took the stream had nowhere left to go.
    assert non_stream_watch is None
    assert reserved.watches == [None]


# ------------------------------------------- the wait the prompt actually needs


def _big_prompt(tokens: int) -> list[dict[str, Any]]:
    """A prompt that estimates to about *tokens* (the estimator is four bytes a token)."""
    return [{"role": "user", "content": "x" * (tokens * 4)}]


@needs_timeout
async def test_a_cold_prefill_longer_than_the_base_wait_is_not_cancelled_mid_prefill():
    """A long cold prefill is given the time its own un-cached work needs.

    The engine needs longer than the base wait to produce a first token -- what a
    cold prefill of a long prompt costs -- but well inside the budget that
    prompt's un-cached estimate earns. A flat deadline cancelled the attempt at
    the base wait, which aborts the request at the engine, discards the prefill
    it had already done, and re-sends the prompt cold to the offload route.
    """
    engine = _Engine("engine", answered=True, delay=0.3)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=0.1)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)

    chunks = await _collect(router.stream_chat_completion(MODEL, _big_prompt(24_576)))

    assert _content(chunks) == "engine"
    assert reserved.calls == 0
    assert engine.cancelled == 0
    (watch,) = engine.watches
    assert isinstance(watch, FirstTokenWatch)
    assert watch.wait_seconds > policy.wait_seconds


@needs_timeout
async def test_a_short_prompt_still_offloads_near_the_base_wait():
    """A small but nonzero prompt gets only a small allowance, not a cold wait."""
    messages = _prompt(128)
    tokens = estimate_prefill_tokens(messages)
    assert tokens > 0
    engine = _Engine("engine", answered=True, delay=0.3)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=0.1)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)

    chunks = await _collect(router.stream_chat_completion(MODEL, messages))

    assert _content(chunks) == "reserved"
    assert engine.cancelled == 1
    (watch,) = engine.watches
    assert watch.uncached_prefill_tokens == tokens
    assert watch.wait_seconds == pytest.approx(policy.engine_wait_seconds(tokens))
    assert watch.wait_seconds < 0.2


@needs_timeout
async def test_a_fallback_stream_is_watched_under_its_own_budget():
    """The fallback call site scales the wait too, not just the primary's."""
    first = _Engine("first", fail_with=RuntimeError("503"))
    second = _Engine("second", answered=True, delay=0.3)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=0.1)
    router = _router([(first, 1.0), (second, 1.0), (reserved, 1.0)], policy)

    chunks = await _collect(router.stream_chat_completion(MODEL, _big_prompt(24_576)))

    assert _content(chunks) == "second"
    assert reserved.calls == 0
    (watch,) = second.watches
    assert isinstance(watch, FirstTokenWatch)
    assert watch.wait_seconds > policy.wait_seconds


# ---------------------------------------------------- one decision per request


async def test_an_engine_that_kept_one_request_waiting_takes_the_next():
    """Nothing is held against the engine: the next request is sent to it as usual."""
    engine = _Engine("engine")
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.05))

    offloaded = await _collect(router.stream_chat_completion(MODEL, MESSAGES))
    engine.gate.set()  # the engine's queue drains
    served = await _collect(router.stream_chat_completion(MODEL, MESSAGES))
    answered = await router.chat_completion(MODEL, MESSAGES)

    assert _content(offloaded) == "reserved"
    assert _content(served) == "engine"
    assert [block.get("offload") for block in _routing(served)] == [None]
    assert answered["choices"][0]["message"]["content"] == "engine"
    assert "offload" not in answered["_routing"]
    assert engine.calls == 3
    assert reserved.calls == 1


async def test_each_request_waits_from_its_own_start():
    """Two requests queued at the same engine: only the one past its own wait moves."""
    engine = _Engine("engine")
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.4))
    loop = asyncio.get_running_loop()

    early = asyncio.create_task(_collect(router.stream_chat_completion(MODEL, MESSAGES)))
    await asyncio.sleep(0.2)
    late = asyncio.create_task(_collect(router.stream_chat_completion(MODEL, MESSAGES)))
    # The engine starts answering between the two deadlines: 0.5s after the
    # early request (past its 0.4s) and 0.3s after the late one (within its own).
    loop.call_later(0.3, engine.gate.set)

    assert _content(await early) == "reserved"
    assert _content(await late) == "engine"
    assert engine.cancelled == 1
    assert reserved.calls == 1


async def test_output_a_processor_holds_back_is_not_an_engine_wait(monkeypatch):
    """A MiniMax ``<think>`` block the adapter strips out is the engine answering.

    The real adapter and processor: ``think_block`` yields nothing until the
    block closes, so the router sees no first token for far longer than the
    wait. The adapter reports the first output it reads, and the request stays.
    """
    thinker = OpenAICompatAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider="thinker",
            base_url="http://localhost:8001/v1",
            api_key="k",
            endpoint_id=f"{MODEL}:thinker-api",
            processor="think_block",
        )
    )
    thinker.http = AsyncHTTPClient()

    async def upstream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[str, None]:
        yield _chunk({"role": "assistant", "content": ""})
        yield _chunk({"content": "<think>"})
        for _ in range(6):
            await asyncio.sleep(0.05)  # 0.3s of thinking against a 0.1s wait
            yield _chunk({"content": "still thinking. "})
        yield _chunk({"content": "</think>answer"})
        yield _chunk({}, finish_reason="stop")
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(thinker.http, "stream_post", upstream)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    router = _router([(thinker, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.1))

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _content(chunks) == "answer"
    # The adapter's usage chunk carries a ``_routing`` block of its own; neither
    # it nor the router's says the request moved.
    assert not any(block.get("offload") or block.get("fallback") for block in _routing(chunks))
    assert reserved.calls == 0


async def test_time_in_the_gateway_queue_does_not_count_against_the_engine():
    """The watch pauses while the request waits for a slot and restarts when it is sent."""
    limiter = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=10.0)
    reset_upstream_limiter(limiter)
    engine = _Engine("engine", answered=True, delay=0.3, local=False)
    reserved = _Engine("reserved", route_id="offload", answered=True)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.5))
    held = await limiter.acquire("engine", KEY, base_url=engine.config.base_url)
    asyncio.get_running_loop().call_later(0.3, lambda: held.release(status_code=200))

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    # 0.3s queued plus 0.3s at the engine is past the wait, but neither part is.
    assert _content(chunks) == "engine"
    assert reserved.calls == 0


async def test_a_wait_that_ends_in_the_gateway_queue_is_a_queue_wait():
    limiter = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=10.0)
    reset_upstream_limiter(limiter)
    engine = _Engine("engine", answered=True, local=False)
    reserved = _Engine("reserved", route_id="offload", answered=True)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.05))
    held = await limiter.acquire("engine", KEY, base_url=engine.config.base_url)

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _content(chunks) == "reserved"
    assert _routing(chunks)[-1]["offload"] == OFFLOAD_QUEUE_WAIT
    held.release(status_code=200)


async def test_a_non_streaming_request_is_never_cut_short():
    engine = _Engine("engine", answered=True, delay=0.1)
    reserved = _Engine("reserved", route_id="offload", answered=True)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.02))

    resp = await router.chat_completion(MODEL, MESSAGES)

    assert resp["choices"][0]["message"]["content"] == "engine"
    assert reserved.calls == 0


async def test_without_an_offload_route_nothing_is_watched():
    engine = _Engine("engine", answered=True, delay=0.05)
    other = _Engine("other", answered=True)
    router = _router([(engine, 1.0), (other, 1.0)])

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _content(chunks) == "engine"
    assert engine.watches == [None]


async def test_a_pinned_stream_waits_as_long_as_its_engine_needs():
    engine = _Engine("engine", answered=True, delay=0.1)
    reserved = _Engine("reserved", route_id="offload", answered=True)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.02))

    chunks = await _collect(
        router.stream_chat_completion(
            MODEL,
            MESSAGES,
            routing_options=RoutingRequestOptions(pin_provider="m:engine-api"),
        )
    )

    assert _content(chunks) == "engine"
    assert engine.watches == [None]


async def test_with_the_offload_route_unavailable_a_stream_waits_for_its_engine():
    engine = _Engine("engine", answered=True, delay=0.1)
    reserved = _Engine("reserved", route_id="offload", answered=True)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.02))
    for _ in range(10):
        router.endpoint_health_registry.record_failure("m:reserved-api", reason="test")

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _content(chunks) == "engine"
    # With nowhere to offload it, the attempt had no first-token deadline.
    assert engine.watches == [None]


async def test_a_caller_the_offload_route_holds_no_key_for_waits_for_its_engine():
    """A free caller, and an offload route whose only key is reserved for pro and up.

    Cutting the stream short would abort the request at the engine only for the
    offload route to refuse it before sending anything, and put it back in the
    engine's queue behind everyone who arrived since.
    """
    engine = _Engine("engine", answered=True, delay=0.1)
    reserved = OpenAICompatAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider="reserved",
            base_url="https://reserved.example/v1",
            api_keys=["pro-only-key"],
            endpoint_id=f"{MODEL}:reserved-api",
            route_metadata={"route_id": "offload"},
        )
    )
    reserved._key_pool.set_key_min_role("pro-only-key", "pro")
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.02))

    with req_ctx.push(**{req_ctx.USER_ROLE: "free"}):
        chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _content(chunks) == "engine"
    assert engine.watches == [None]
    assert engine.cancelled == 0
    assert [block.get("offload") for block in _routing(chunks)] == [None]


async def test_a_client_that_hangs_up_while_waiting_is_not_offloaded():
    engine = _Engine("engine")
    reserved = _Engine("reserved", route_id="offload", answered=True)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=5.0))

    task = asyncio.create_task(_collect(router.stream_chat_completion(MODEL, MESSAGES)))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert engine.cancelled == 1
    assert reserved.calls == 0


# ------------------------------------- evidence: warm, stale, and unrelated hints
#
# The wait is sized on the *un-cached* prefill, so it inherits that estimate's
# evidence problem. ``affinity_key`` is the API-key hash and the hint table keeps
# one prefix per (key, endpoint): a sibling conversation's hint reads as "warm"
# for a prompt this engine has never seen. Here the failure direction is the
# opposite of selection's -- a too-short wait cancels a cold prefill -- so the
# wait requires the conversation fingerprint and charges a request it cannot
# identify in full.


def _prompt(tokens: int, fill: str = "x") -> list[dict[str, Any]]:
    return [{"role": "user", "content": fill * (tokens * 4)}]


def _remember(router: FixedRouter, endpoint_id: str, tokens: int) -> None:
    """Record a completed prefill of a ``tokens``-sized prompt on ``endpoint_id``."""
    messages = _prompt(tokens)
    tracker = router.prefill_load
    tracker.release(
        tracker.acquire(
            endpoint_id,
            tokens,
            affinity_key="u1",
            fingerprint=conversation_fingerprint(messages),
            anchor=prompt_anchor(messages),
        ),
        prefill_confirmed=True,
    )


def _count_prompt_passes(monkeypatch):
    """Count the two whole-prompt hash passes without changing their answers."""
    counts = {"anchors": 0, "holds": 0}
    real_anchor = prefill_load.prompt_anchor
    real_holds = prefill_load._anchor_holds

    def anchor(messages):
        counts["anchors"] += 1
        return real_anchor(messages)

    def holds(messages, stored):
        counts["holds"] += 1
        return real_holds(messages, stored)

    monkeypatch.setattr(routers_module, "prompt_anchor", anchor)
    monkeypatch.setattr(prefill_load, "_anchor_holds", holds)
    return counts


def _count_strict_estimates(router: FixedRouter):
    """Record calls that ask ``uncached_estimate`` to verify the anchor."""
    calls = []
    original = router.prefill_load.uncached_estimate

    def spy(endpoint_id, tokens, affinity_key=None, **kwargs):
        if kwargs.get("messages") is not None:
            calls.append((endpoint_id, tokens, kwargs.get("fingerprint")))
        return original(endpoint_id, tokens, affinity_key, **kwargs)

    router.prefill_load.uncached_estimate = spy
    return calls


@needs_timeout
async def test_extension_off_does_no_extra_whole_prompt_work(monkeypatch):
    """The dark-cost finding: a disabled extension must not size anything.

    With the extension off the wait is the configured base, which is logged
    without reading the prompt. Both whole-prompt passes -- the anchor and its
    verification on the next turn -- and the strict estimate exist only to size
    an extended wait, so none of them may run when the switch is off.
    """
    monkeypatch.setattr(offload, "OFFLOAD_ENGINE_WAIT_EXTENSION", False)
    # Locality is a separate whole-prompt reader and is on by default; disable
    # it here so the count isolates the work attributable to engine waiting.
    monkeypatch.setattr(prefill_load, "LOCALITY_ENABLED", False, raising=False)
    counts = _count_prompt_passes(monkeypatch)
    engine = _Engine("engine", answered=True)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=0.1)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)
    strict = _count_strict_estimates(router)
    req_ctx.set({"affinity_key": "u1"})

    await _collect(router.stream_chat_completion(MODEL, _prompt(24_000)))
    await _collect(router.stream_chat_completion(MODEL, _prompt(24_576)))

    assert counts == {"anchors": 0, "holds": 0}
    assert strict == []
    assert [watch.wait_seconds for watch in engine.watches] == [0.1, 0.1]


def _fork(tokens: int, *, edited: bool = False) -> list[dict[str, Any]]:
    """Two turns with the same opening fingerprint but an edited last turn."""
    return [
        {"role": "system", "content": "You are a careful assistant."},
        {"role": "user", "content": "Opening that never changes."},
        {"role": "assistant", "content": "Understood."},
        {"role": "user", "content": ("y" if edited else "x") * (tokens * 4)},
    ]


@needs_timeout
async def test_an_edited_fork_with_the_same_fingerprint_is_charged_cold():
    """The mutation-control regression for ``messages=messages``.

    The fingerprint reads only the opening, so this fork passes the cheap
    identity check. Only the stored anchor proves that the remembered prompt is
    still a prefix of this one; without the messages argument the estimate
    would read warm, the short wait would cancel the cold prefill, and the
    request would be offloaded -- the original defect.
    """
    engine = _Engine("engine", answered=True, delay=0.5)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=0.1)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)
    req_ctx.set({"affinity_key": "u1"})
    first = _fork(20_000)
    second = _fork(20_000, edited=True)
    assert conversation_fingerprint(first) == conversation_fingerprint(second)
    assert prompt_anchor(first) != prompt_anchor(second)

    await _collect(router.stream_chat_completion(MODEL, first))
    tokens = estimate_prefill_tokens(second)
    # A loose estimate really would discount this fork; the strict one must not.
    assert (
        router.prefill_load.uncached_estimate(
            "m:engine-api", tokens, "u1", fingerprint=conversation_fingerprint(second)
        )
        < tokens
    )

    chunks = await _collect(router.stream_chat_completion(MODEL, second))

    assert _content(chunks) == "engine"
    assert engine.cancelled == 0
    watch = engine.watches[-1]
    assert watch.uncached_prefill_tokens == tokens
    assert watch.wait_seconds == pytest.approx(policy.engine_wait_seconds(tokens))


@needs_timeout
async def test_a_priority_attempt_reuses_the_waits_strict_estimate(monkeypatch):
    """One strict estimate per attempt, even when both readers need it.

    A priority-scheduling endpoint reads the un-cached estimate too. When an
    extended wait already measured it on this endpoint, priority must reuse
    that answer instead of verifying the same anchor a second time.
    """
    counts = _count_prompt_passes(monkeypatch)
    engine = _Engine("engine", answered=True)
    engine.config.priority_scheduling = True
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=0.1)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)
    strict = _count_strict_estimates(router)
    req_ctx.set({"affinity_key": "u1"})

    await _collect(router.stream_chat_completion(MODEL, _prompt(4_000)))
    await _collect(router.stream_chat_completion(MODEL, _prompt(4_016)))

    assert len(strict) == 2
    assert all(fingerprint is not None for _, _, fingerprint in strict)
    assert counts == {"anchors": 2, "holds": 1}
    assert all(wait.wait_seconds > policy.wait_seconds for wait in engine.watches)


@needs_timeout
async def test_a_fallback_with_no_offload_deadline_sizes_no_wait(monkeypatch):
    """A ``None`` queue deadline means no fallback watch, and no prompt work.

    The offload route's circuit is open, so neither the primary nor a fallback
    could offload. Checking only that an offload policy exists would compute an
    anchor and a strict estimate for a wait that can never be armed.
    """
    # Isolate the engine-wait feature from locality's own anchor work.
    monkeypatch.setattr(prefill_load, "LOCALITY_ENABLED", False, raising=False)
    counts = _count_prompt_passes(monkeypatch)
    first = _Engine("first", fail_with=RuntimeError("503"))
    second = _Engine("second", answered=True)
    reserved = _Engine("reserved", route_id="offload", answered=True)
    router = _router([(first, 1.0), (second, 1.0), (reserved, 1.0)], _policy(0.05))
    strict = _count_strict_estimates(router)
    for _ in range(10):
        router.endpoint_health_registry.record_failure("m:reserved-api", reason="test")

    chunks = await _collect(router.stream_chat_completion(MODEL, _prompt(24_000)))

    assert _content(chunks) == "second"
    assert all(watch is None for watch in first.watches + second.watches)
    assert strict == []
    assert counts == {"anchors": 0, "holds": 0}


@needs_timeout
async def test_a_warm_continuation_keeps_the_base_wait():
    """A real cache hit prefills its delta, so it is sized on the delta.

    The 576-token growth earns only a small addition to the base wait, and the
    engine answers well inside it. Sizing on the total prompt would hold the
    request for a prefill the cache has already done. The delay is deliberately
    below but not adjacent to that deadline: this test also guards regressions
    under parallel CI, where a 50 ms margin was observed to flake.
    """
    engine = _Engine("engine", answered=True, delay=0.25)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=0.1)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)
    req_ctx.set({"affinity_key": "u1"})
    _remember(router, "m:engine-api", 24_000)

    chunks = await _collect(router.stream_chat_completion(MODEL, _prompt(24_576)))

    assert _content(chunks) == "engine"
    assert engine.cancelled == 0
    (watch,) = engine.watches
    assert watch.wait_seconds == pytest.approx(policy.engine_wait_seconds(576))
    assert watch.wait_seconds < policy.engine_wait_seconds(24_576) / 3
    assert watch.base_wait_seconds == policy.wait_seconds
    assert watch.uncached_prefill_tokens == 576


@needs_timeout
async def test_a_stale_hint_does_not_shorten_the_wait():
    """A restart empties the cache but not the hint table; forgetting restores it.

    ``forget_endpoint`` is what an endpoint failure calls. After it the request
    is a cold prefill of the whole prompt again, and the wait it is given is the
    one that prefill needs -- otherwise a restart would reintroduce the
    premature cancellation the correction exists to remove.
    """
    engine = _Engine("engine", answered=True, delay=0.3)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=0.1)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)
    req_ctx.set({"affinity_key": "u1"})
    _remember(router, "m:engine-api", 24_000)
    router.prefill_load.forget_endpoint("m:engine-api")

    chunks = await _collect(router.stream_chat_completion(MODEL, _prompt(24_576)))

    assert _content(chunks) == "engine"
    assert engine.cancelled == 0
    (watch,) = engine.watches
    assert watch.wait_seconds == pytest.approx(policy.engine_wait_seconds(24_576))


@needs_timeout
async def test_an_unrelated_conversation_does_not_shorten_the_wait():
    """The same key and the same endpoint, but a different conversation.

    The hint belongs to conversation A. Conversation B shares only the API key,
    so its prompt is a cold prefill and must be given the whole budget. Sized on
    the caller-scoped hint it would have received ~0.33 s with the additive
    rate, been cancelled at 0.3 s, and re-prefilled cold on the offload route -- the original defect,
    reached through the evidence gap rather than the deadline.
    """
    engine = _Engine("engine", answered=True, delay=0.3)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=0.1)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)
    req_ctx.set({"affinity_key": "u1"})
    _remember(router, "m:engine-api", 24_000)

    chunks = await _collect(router.stream_chat_completion(MODEL, _prompt(24_576, "y")))

    assert _content(chunks) == "engine"
    assert engine.cancelled == 0
    (watch,) = engine.watches
    assert watch.wait_seconds == pytest.approx(policy.engine_wait_seconds(24_576))


@needs_timeout
async def test_a_large_prompt_is_bounded_by_the_wait_ceiling():
    """The extension is bounded, so a wedged engine still fails over."""
    engine = _Engine("engine", answered=True, delay=0.01)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=1.0)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)

    chunks = await _collect(router.stream_chat_completion(MODEL, _prompt(200_000)))

    assert _content(chunks) == "engine"
    (watch,) = engine.watches
    # At the calibrated rate 200k would need ~78 s; the ceiling keeps it at 8.
    assert watch.wait_seconds == pytest.approx(OFFLOAD_MAX_WAIT_SECONDS)
    assert policy.engine_wait_seconds(200_000) == pytest.approx(OFFLOAD_MAX_WAIT_SECONDS)
    assert watch.base_wait_seconds == policy.wait_seconds
    assert watch.uncached_prefill_tokens == 200_000


@needs_timeout
async def test_the_adaptive_wait_does_not_extend_the_queue_wait():
    """Queue waiting is still bounded by the configured wait, not by prefill.

    A large prompt now earns a long *engine* budget. That must not become a long
    tolerance for this gateway's own outbound queue: the engine is not even
    occupied yet, and the offload route can serve instead.
    """
    limiter = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=10.0)
    reset_upstream_limiter(limiter)
    engine = _Engine("engine", answered=True, local=False)
    reserved = _Engine("reserved", route_id="offload", answered=True)
    policy = _policy(wait_seconds=0.05)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)
    held = await limiter.acquire("engine", KEY, base_url=engine.config.base_url)

    started = time.monotonic()
    chunks = await _collect(router.stream_chat_completion(MODEL, _prompt(100_000)))
    elapsed = time.monotonic() - started

    assert _content(chunks) == "reserved"
    assert _routing(chunks)[-1]["offload"] == OFFLOAD_QUEUE_WAIT
    # The engine budget for this prompt reaches the 8 s ceiling; the queue
    # wait is still the configured base and left at 0.05 s.
    assert policy.engine_wait_seconds(100_000) == pytest.approx(OFFLOAD_MAX_WAIT_SECONDS)
    assert elapsed < 0.6
    held.release(status_code=200)


# ----------------------------------------- back to an engine that was cut short
#
# The offload route failed after the engine's wait cut the stream short. The
# engine never answered, so the request goes back to it and waits this time.


class _SlowThenFailing(_Engine):
    """An engine too slow to answer in time, that fails outright when retried."""

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[str, None]:
        if self.calls:
            self.fail_with = RuntimeError("engine 503")
        async for chunk in super().stream_chat_completion(messages, **params):
            yield chunk


async def test_a_stream_cut_short_goes_back_to_its_engine_when_the_offload_route_fails():
    engine = _Engine("engine", answered=True, delay=0.2)
    reserved = _Engine("reserved", route_id="offload", fail_with=RuntimeError("upstream 503"))
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.05))

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _content(chunks) == "engine"
    assert engine.calls == 2
    assert engine.cancelled == 1
    first_watch, retry_watch = engine.watches
    assert isinstance(first_watch, FirstTokenWatch)
    # With nowhere left to go, the retry waits as long as the engine needs.
    assert retry_watch is None
    served = _routing(chunks)[-1]
    assert served["endpoint_id"] == "m:engine-api"
    assert served["fallback"] is True
    assert served["offload"] == OFFLOAD_ENGINE_WAIT
    assert served["offload_endpoint_id"] == "m:reserved-api"
    assert [(a["endpoint_id"], a["error_type"]) for a in served["failed_attempts"]] == [
        ("m:engine-api", "EngineWaitExpired"),
        ("m:reserved-api", "RuntimeError"),
    ]


async def test_a_stream_whose_retry_fails_reports_the_engines_own_error():
    """Not the deadline that cut its first attempt short."""
    engine = _SlowThenFailing("engine")
    reserved = _Engine("reserved", route_id="offload", fail_with=RuntimeError("upstream 503"))
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.05))

    with pytest.raises(RuntimeError, match="engine 503") as caught:
        await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    routing = caught.value._routing
    assert routing["endpoint_id"] == "m:engine-api"
    assert "fallback" not in routing
    assert routing["offload"] == OFFLOAD_ENGINE_WAIT
    assert routing["offload_endpoint_id"] == "m:reserved-api"
    assert [a["endpoint_id"] for a in routing["failed_attempts"]] == [
        "m:engine-api",
        "m:reserved-api",
        "m:engine-api",
    ]


@needs_timeout
async def test_a_warm_continuation_through_the_router_keeps_the_short_wait():
    """A warm continuation is not charged as a cold prefill.

    The hint's anchor is what proves the prompt still contains the remembered
    one, and the wait is sized on the un-cached remainder. When the anchor is
    not computed, the strict estimate counts the whole prompt as un-cached and
    the warm continuation is given the cold wait -- up to the ceiling.
    """
    engine = _Engine("engine", answered=True, delay=0.25)
    reserved = _Engine("reserved", route_id="offload", answered=True, prelude=False)
    policy = _policy(wait_seconds=0.1)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)
    req_ctx.set({"affinity_key": "u1"})

    first = _prompt(24_000)
    await _collect(router.stream_chat_completion(MODEL, first))
    # The second turn grows the prompt, so it prefills only the growth.
    second = _prompt(24_576)
    chunks = await _collect(router.stream_chat_completion(MODEL, second))

    assert _content(chunks) == "engine"
    # The second turn's watch is the last one the engine saw.
    watch = engine.watches[-1]
    assert watch.uncached_prefill_tokens < 1_000


@needs_timeout
async def test_the_expired_attempt_logs_its_own_wait(caplog, monkeypatch):
    """Both telemetry events describe the attempt that expired.

    The offload route is chosen after the expiry, so logging its own numbers
    would report a route that never ran under a wait. Lowering the ceiling just
    for this test keeps the expiry real without sleeping for the full eight
    seconds; the fields still describe the deadline that actually armed.
    """
    monkeypatch.setattr(offload, "OFFLOAD_MAX_WAIT_SECONDS", 0.2)
    engine = _Engine("engine", answered=False, delay=0.0)
    reserved = _Engine("reserved", route_id="offload", answered=True)
    policy = _policy(wait_seconds=0.1)
    router = _router([(engine, 1.0), (reserved, 1.0)], policy)
    req_ctx.set({"affinity_key": "u1"})
    expected_wait = policy.engine_wait_seconds(24_576)

    with caplog.at_level(logging.INFO):
        chunks = await _collect(router.stream_chat_completion(MODEL, _prompt(24_576)))

    assert _content(chunks) == "reserved"
    expired = [r for r in caplog.records if r.getMessage() == "route_engine_wait_expired"]
    offloads = [r for r in caplog.records if r.getMessage() == "route_offload"]
    assert expired and offloads
    expired_fields = expired[0].__dict__
    offload_fields = offloads[-1].__dict__
    assert expired_fields["endpoint_id"] == "m:engine-api"
    assert offload_fields["endpoint_id"] == "m:reserved-api"
    assert offload_fields["reason"] == OFFLOAD_ENGINE_WAIT
    assert offload_fields["wait_seconds"] == policy.wait_seconds
    for fields in (expired_fields, offload_fields):
        assert fields["engine_wait_uncached_tokens"] == 24_576
        assert fields["engine_wait_seconds"] == pytest.approx(expected_wait)


@needs_timeout
async def test_a_queue_wait_offload_reports_no_engine_wait(caplog):
    """A queue expiry must not borrow engine-wait numbers from another event."""
    limiter = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=10.0)
    reset_upstream_limiter(limiter)
    engine = _Engine("engine", answered=True, local=False)
    reserved = _Engine("reserved", route_id="offload", answered=True)
    router = _router([(engine, 1.0), (reserved, 1.0)], _policy(wait_seconds=0.05))
    held = await limiter.acquire("engine", KEY, base_url=engine.config.base_url)

    with caplog.at_level(logging.INFO):
        chunks = await _collect(router.stream_chat_completion(MODEL, _prompt(100_000)))

    assert _content(chunks) == "reserved"
    offloads = [r for r in caplog.records if r.getMessage() == "route_offload"]
    assert offloads
    fields = offloads[-1].__dict__
    assert fields["reason"] == OFFLOAD_QUEUE_WAIT
    assert fields["engine_wait_seconds"] is None
    assert fields["engine_wait_uncached_tokens"] is None
    held.release(status_code=200)
