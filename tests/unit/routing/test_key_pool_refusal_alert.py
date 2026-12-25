"""A refusal by a route's own key pool is logged under its own name and raises its alert.

A route with no usable key refuses each request before anything is sent. No
circuit opens for that, and while another route of the model answers, no client
notices, so the ``key_pool_exhaustion_burst`` alert is how an operator learns of
it. The alert counts the log event of each refusal, by name.

The adapters mark such a refusal ``uncharged_policy_refusal``, as the outbound
gate marks an attempt it blocks. While the mark was read before the kind of
refusal, every one was logged under the gate's name; RouteWise's hedge logged
none, and neither did RouteWise when the gate refused the route it had just
chosen. The alert could not fire, and the tests of its two halves still passed,
because they built the exception or the log record by hand. So here a real
adapter refuses, behind the gate, and its log records go to the real rule.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from routing.protocols import RoutingRequestOptions
from routing.routers import FixedRouter
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import UpstreamConcurrencyLimiter, reset_upstream_limiter
from serving.observability import alerts as alerts_module
from serving.observability.alert_config import KeyPoolExhaustionBurstConfig
from serving.observability.alert_rules import KeyPoolExhaustionBurstRule
from serving.routing_runtime.fence import RoutingSecurityGate
from serving.utils import context as req_ctx
from tests.fixtures.routewise import _FakeRouteTable

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterator

MODEL = "m"
REFUSING = f"{MODEL}:refusing-api"
OTHER = f"{MODEL}:other-api"
KEY = "sk-only"
_MESSAGES = [{"role": "user", "content": "hi"}]

#: Why the refusing route cannot use its one key, and the event that says so.
_REFUSALS = {
    "muted": "key_pool_exhausted_skip_breaker",
    "deleted": "key_pool_empty_skip_breaker",
    "reserved": "role_restricted_skip_breaker",
    "account-full": "gateway_throttle_skip_breaker",
}
_ROUTERS = pytest.mark.parametrize("router_kind", ["fixed", "routewise", "routewise-hedged"])
_PATHS = pytest.mark.parametrize("stream", [False, True], ids=["chat", "stream"])


class _OtherRoute(BaseAdapter):
    """The model's other route, healthy. It answers once ``answer_when`` holds."""

    def __init__(self, answer_when: Callable[[], bool] = lambda: True) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider="other",
                base_url="https://other.example/v1",
                endpoint_id=OTHER,
            )
        )
        self._answer_when = answer_when

    async def _ready(self) -> None:
        deadline = time.monotonic() + 2.0
        while not self._answer_when() and time.monotonic() < deadline:
            await asyncio.sleep(0.005)

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        await self._ready()
        return self.format_response(content="other", model=MODEL)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        await self._ready()
        yield self.format_stream_chunk(content="other", model=MODEL)


@pytest.fixture
async def refusing_route(request) -> AsyncGenerator[OpenAICompatAdapter, None]:
    """A real route that cannot use its one key, for the reason in ``request.param``.

    With ``"usable"`` it can: what blocks it is then up to the test.
    """
    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=0.0)
    )
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider="refusing",
            base_url="https://refusing.example/v1",
            provider_model_id=MODEL,
            api_keys=[KEY],
            endpoint_id=REFUSING,
        )
    )
    # Every refusal here comes before anything is sent: any call would be a bug.
    adapter.http = MagicMock()
    pool = adapter._key_pool
    assert pool is not None
    in_use = None
    if request.param == "muted":
        pool._keys[0].cooldown_until = float("inf")
    elif request.param == "deleted":
        pool.remove_key(KEY)
    elif request.param == "reserved":
        pool.set_key_min_role(KEY, "admin")
    elif request.param == "account-full":
        # Another request holds the one place this account has.
        in_use = await adapter._acquire_upstream_slot(KEY)
    yield adapter
    if in_use is not None:
        in_use.release()
    reset_upstream_limiter()
    adapter.http.json_post.assert_not_called()
    adapter.http.stream_post.assert_not_called()


@pytest.fixture
def cards(monkeypatch) -> Iterator[list[str]]:
    """The incident keys of the alert cards that would be posted. Nothing is sent."""
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.example.invalid/key-pool")
    alerts_module.reset_dedupe_state()
    posted: list[str] = []

    async def capture(_url: str, _message: str, *, dedupe_key: str = "", **_kwargs: Any) -> bool:
        posted.append(dedupe_key)
        return True

    with patch("serving.observability.alerts._post_to_slack", new=capture):
        yield posted
    alerts_module.reset_dedupe_state()


def _router(kind: str, first: BaseAdapter, second: BaseAdapter) -> FixedRouter | RouteWiseRouter:
    """Route the model over both, behind the gate, with every request sent to ``first``."""
    if kind == "fixed":
        fixed = FixedRouter(dispatch_gate=RoutingSecurityGate())
        fixed.register_route(MODEL, [(first, 1.0), (second, 1.0)])
        fixed._select_adapter = lambda model_id, **kw: first  # type: ignore[assignment]
        return fixed
    # With no budget to spend on speed, RouteWise buys the cheaper route, the
    # first. Only the second has been answering within the latency target, so a
    # hedge backs the first up with it.
    first.config.pricing = {"prompt": "1", "completion": "2"}
    second.config.pricing = {"prompt": "3", "completion": "6"}
    table = _FakeRouteTable()
    table.add(MODEL, [(first, 0.5), (second, 0.5)])
    routewise = RouteWiseRouter(
        route_table=table,
        config=RouteWiseConfig(
            budget_alpha=0.0,
            latency_slo_sec=0.04,
            latency_hedge_mode="probability_target" if kind == "routewise-hedged" else "disabled",
        ),
        dispatch_gate=RoutingSecurityGate(),
    )
    now = time.time()
    routewise._latency_profiles[first.config.endpoint_id].record(now, 100.0)
    routewise._latency_profiles[second.config.endpoint_id].record(now, 1.0)
    return routewise


async def _ask(router: FixedRouter | RouteWiseRouter, *, stream: bool) -> str:
    """Send one free user's request and return the content of its answer."""
    options = RoutingRequestOptions(caller_role="free")
    with req_ctx.push(user_role="free"):
        if not stream:
            response = await router.chat_completion(MODEL, _MESSAGES, routing_options=options)
            return response["choices"][0]["message"]["content"]
        content = ""
        async for chunk in router.stream_chat_completion(MODEL, _MESSAGES, routing_options=options):
            for choice in chunk.get("choices") or [] if isinstance(chunk, dict) else []:
                content += (choice.get("delta") or {}).get("content") or ""
        return content


def _refusals(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The log records the health registry wrote about the refusing route."""
    return [r for r in caplog.records if getattr(r, "endpoint_id", None) == REFUSING]


@_PATHS
@_ROUTERS
@pytest.mark.parametrize(
    ("refusing_route", "event"), _REFUSALS.items(), ids=_REFUSALS, indirect=["refusing_route"]
)
async def test_a_refusal_is_logged_once_under_its_own_name(
    refusing_route, event, router_kind, stream, caplog
):
    router = _router(router_kind, refusing_route, _OtherRoute())

    with caplog.at_level(logging.INFO, logger="routing.routers"):
        assert await _ask(router, stream=stream) == "other"

    assert [r.event for r in _refusals(caplog)] == [event]


@_PATHS
@pytest.mark.parametrize(
    ("refusing_route", "event"), _REFUSALS.items(), ids=_REFUSALS, indirect=["refusing_route"]
)
async def test_a_hedges_refused_backup_is_logged_under_its_own_name(
    refusing_route, event, stream, caplog
):
    """The first route is slow, and the route RouteWise picks to back it up refuses."""
    slow = _OtherRoute(answer_when=lambda: bool(_refusals(caplog)))
    router = _router("routewise-hedged", slow, refusing_route)

    with caplog.at_level(logging.INFO, logger="routing.routers"):
        assert await _ask(router, stream=stream) == "other"

    assert [r.event for r in _refusals(caplog)] == [event]


@_PATHS
@_ROUTERS
@pytest.mark.parametrize("refusing_route", ["muted", "deleted"], indirect=True)
async def test_a_burst_of_refusals_raises_the_alert(
    refusing_route, router_kind, stream, caplog, cards
):
    """With the rule's own settings, and although every request is answered."""
    router = _router(router_kind, refusing_route, _OtherRoute())
    rule = KeyPoolExhaustionBurstRule(KeyPoolExhaustionBurstConfig())

    with caplog.at_level(logging.INFO, logger="routing.routers"):
        for _ in range(13):
            assert await _ask(router, stream=stream) == "other"
    records = _refusals(caplog)
    # One for each request: none was charged to the route, or its circuit would
    # have opened after a few and kept the rest away.
    assert len(records) == 13

    for record in records[:12]:
        await rule.on_record(record)
    assert cards == []
    await rule.on_record(records[12])
    assert cards == [f"key_pool_exhaustion_burst:{REFUSING}"]


@pytest.mark.parametrize("refusing_route", ["usable"], indirect=True)
async def test_an_attempt_the_gate_blocks_keeps_the_gates_name(refusing_route, caplog):
    """The route has a usable key, and an administrator has just given it no weight."""
    router = _router("fixed", refusing_route, _OtherRoute())
    router.dispatch_gate.observe_local_zero_weight_endpoint(MODEL, REFUSING)

    with caplog.at_level(logging.INFO, logger="routing.routers"):
        assert await _ask(router, stream=False) == "other"

    assert [r.event for r in _refusals(caplog)] == ["security_policy_skip_breaker"]
