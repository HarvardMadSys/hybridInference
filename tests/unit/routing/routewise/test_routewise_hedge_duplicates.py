"""RouteWise uses empirical TTFTs for hedging and bounds request refusals.

- A primary that refused the request as malformed (FixedRouter's request
  refusals) or as too long for its window started a backup at once, which
  refused it again.
- RouteWise's re-solves had no bound on such refusals; FixedRouter stops after
  two (``request_refusals_end_fallback``).
- The stream race deadline (``HedgeStreamRaceTimeout``) was charged to both
  legs' breakers; see ``test_routewise_hedging`` for that one.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from tests.fixtures.routewise import _FakeRouteTable, _make_adapter


class _Status(RuntimeError):
    def __init__(self, status_code: int, message: str | None = None) -> None:
        super().__init__(message or f"upstream answered {status_code}")
        self.status_code = status_code


def _content(text: str) -> dict[str, Any]:
    return {"choices": [{"delta": {"content": text}}]}


def _hedging_router(seen: dict[str, list[int]]) -> tuple[RouteWiseRouter, Any, Any]:
    a = _make_adapter(endpoint_id="m:a", prompt_price="0.15", completion_price="1.15")
    b = _make_adapter(endpoint_id="m:b", prompt_price="0.3", completion_price="1.2")

    def leg(name: str, ttft_sec: float):
        async def stream(messages, **params):
            seen[name].append(sum(len(m["content"]) for m in messages))
            await asyncio.sleep(ttft_sec)
            yield _content(name)
            yield "data: [DONE]\n\n"

        return stream

    a.stream_chat_completion = leg("m:a", 0.6)
    b.stream_chat_completion = leg("m:b", 0.01)
    table = _FakeRouteTable()
    table.add("m", [(a, 1.0), (b, 1.0)])
    router = RouteWiseRouter(
        route_table=table,
        config=RouteWiseConfig(
            random_seed=4,
            budget_alpha=0.0,
            latency_hedge_mode="probability_target",
            latency_slo_sec=0.4,
        ),
    )
    # Correlated history would cause a prompt-length regression to shift
    # both distributions. The empirical TTFTs range from 22 to 40 ms.
    now = time.time()
    router.bootstrap_from_log_rows(
        [
            {
                "timestamp": now,
                "model_id": "m",
                "endpoint_id": endpoint,
                "status_code": 200,
                "ttft_ms": 20 + 2 * k,
                "prompt_tokens": 1000 * k,
            }
            for endpoint in ("m:a", "m:b")
            for _ in range(10)
            for k in range(1, 11)
        ],
        include_envelope=False,
    )
    return router, a, b


@pytest.mark.unit
@pytest.mark.parametrize("prompt_tokens", [5_000, 400_000])
def test_hedge_uses_empirical_ttft_at_every_prompt_length(prompt_tokens):
    router, _a, _b = _hedging_router({"m:a": [], "m:b": []})
    context = {"prompt_tokens": prompt_tokens, "params": {}, "messages": []}
    decision = router._select_decision("m", context)
    try:
        assert decision.metadata["selected_endpoint"] == "m:a"
        adapter = decision.adapter
        now = time.time()
        for elapsed in adapter.hedge_checkpoints_sec:
            dispatch = adapter.checkpoint_backup_selector(elapsed, now)
            if dispatch is None:
                continue
            try:
                # At 360 ms, the entire backup distribution still fits in
                # the remaining 40 ms. The next checkpoint misses the target.
                assert elapsed == pytest.approx(0.36)
                assert dispatch.backup.config.endpoint_id == "m:b"
                assert dispatch.success_probability == pytest.approx(1.0)
            finally:
                dispatch.release()
            break
        else:
            pytest.fail("No feasible hedge was dispatched")
    finally:
        decision.release()


@pytest.mark.unit
async def test_an_ordinary_prompt_still_hedges():
    seen: dict[str, list[int]] = {"m:a": [], "m:b": []}
    router, _a, _b = _hedging_router(seen)
    prompt = [{"role": "user", "content": "word " * 5000}]

    chunks = [chunk async for chunk in router.stream_chat_completion("m", prompt)]

    assert any(
        (c.get("delta") or {}).get("content") == "m:b"
        for chunk in chunks
        if isinstance(chunk, dict)
        for c in chunk.get("choices") or []
    )
    assert len(seen["m:a"]) == len(seen["m:b"]) == 1


# ---------------------------------------------------------------------------
# Refusals that describe the request
# ---------------------------------------------------------------------------


def _priced_router(endpoints: list[tuple[str, str]], **config: Any) -> tuple[Any, list[Any]]:
    adapters = [
        _make_adapter(endpoint_id=endpoint, prompt_price=price, completion_price=price)
        for endpoint, price in endpoints
    ]
    table = _FakeRouteTable()
    table.add("m", [(adapter, 1.0) for adapter in adapters])
    router = RouteWiseRouter(
        route_table=table,
        config=RouteWiseConfig(random_seed=2, budget_alpha=0.0, **config),
    )
    now = time.time()
    for endpoint, _price in endpoints:
        for _ in range(100):
            router._latency_profiles[endpoint].record(now, 10.0)
    return router, adapters


def _failing(calls: dict[str, int], name: str, exc: BaseException):
    async def chat(messages, **params):
        calls[name] = calls.get(name, 0) + 1
        raise exc

    return chat


@pytest.mark.unit
@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(lambda: _Status(400), id="400"),
        pytest.param(
            lambda: _Status(400, "This model's maximum context length is 131072 tokens"),
            id="too-long",
        ),
    ],
)
async def test_a_request_refusal_is_not_sent_to_a_backup(refusal):
    router, (a, b) = _priced_router(
        [("m:a", "0.3"), ("m:b", "0.4")],
        latency_hedge_mode="probability_target",
        latency_slo_sec=3.0,
    )
    calls: dict[str, int] = {}
    a.chat_completion = _failing(calls, "m:a", refusal())
    b.chat_completion = _failing(calls, "m:b", refusal())

    with pytest.raises(_Status):
        await router.chat_completion("m", [{"role": "user", "content": "x"}])

    assert calls == {"m:a": 1}


@pytest.mark.unit
async def test_an_endpoint_fault_still_starts_the_backup_at_once():
    router, (a, b) = _priced_router(
        [("m:a", "0.3"), ("m:b", "0.4")],
        latency_hedge_mode="probability_target",
        latency_slo_sec=3.0,
    )
    calls: dict[str, int] = {}
    a.chat_completion = _failing(calls, "m:a", _Status(503))

    async def served(messages, **params):
        calls["m:b"] = calls.get("m:b", 0) + 1
        return {"choices": [{"message": {"content": "hi"}}], "usage": {}}

    b.chat_completion = served
    started = time.monotonic()
    response = await router.chat_completion("m", [{"role": "user", "content": "x"}])

    assert response["_routing"]["endpoint_id"] == "m:b"
    assert calls == {"m:a": 1, "m:b": 1}
    # Immediately, not at the first checkpoint 0.75 s in.
    assert time.monotonic() - started < 0.5


@pytest.mark.unit
async def test_re_solves_stop_after_two_endpoints_refuse_the_request():
    """FixedRouter's bound, applied across RouteWise's attempts and hedge legs."""
    router, adapters = _priced_router(
        [("m:a", "0.1"), ("m:b", "0.2"), ("m:c", "0.3"), ("m:d", "0.4"), ("m:e", "0.5")],
        latency_hedge_mode="probability_target",
        latency_slo_sec=3.0,
    )
    a, b, c, d, e = adapters
    calls: dict[str, int] = {}
    # Each attempt's primary fails as an endpoint fault and its backup refuses
    # the request as malformed: two attempts, two refusals.
    a.chat_completion = _failing(calls, "m:a", _Status(503))
    b.chat_completion = _failing(calls, "m:b", _Status(400))
    c.chat_completion = _failing(calls, "m:c", _Status(503))
    d.chat_completion = _failing(calls, "m:d", _Status(400))
    e.chat_completion = _failing(calls, "m:e", _Status(400))

    with pytest.raises(_Status):
        await router.chat_completion("m", [{"role": "user", "content": "x"}])

    assert calls == {"m:a": 1, "m:b": 1, "m:c": 1, "m:d": 1}
