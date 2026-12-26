"""Prompt anchors are computed only for attempts whose endpoint reads them.

The anchor (``prefill_load.prompt_anchor``) proves to a later turn that it
contains this prompt, and ``_anchor_holds`` checks that proof; each is a pass
over the whole prompt, about 10 ms for a 3 MB agent history. Their one reader is
the scheduling priority, which only reaches the upstream on a route that runs
sglang priority scheduling -- off in every distribution. Before this, both ran
on every request and every attempt.

What must not change: on a priority-scheduling route the anchor, the hint it is
stored in and the published priority are exactly what they were.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import pytest

from routing import prefill_load, routers as routers_module
from routing.prefill_load import PrefillLoadTracker
from routing.protocols import RoutingRequestOptions
from routing.routers import FixedRouter
from serving.adapters import attempt_context
from serving.adapters.base import BaseAdapter, ModelConfig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_HUGE = "x" * (4 * 300_000)


def _cfg(provider: str, *, priority_scheduling: bool) -> ModelConfig:
    return ModelConfig(
        id="m",
        name="m",
        provider=provider,
        base_url=f"http://{provider}",
        context_length=8192,
        max_output_length=4096,
        priority_scheduling=priority_scheduling,
    )


class _Capturing(BaseAdapter):
    """Answers, and records the priority published for each dispatch."""

    def __init__(self, config: ModelConfig, *, fail: bool = False) -> None:
        super().__init__(config)
        self.fail = fail
        self.seen: list[Any] = []

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        self.seen.append(attempt_context.get_attempt_state().priority)
        if self.fail:
            raise RuntimeError("down")
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        self.seen.append(attempt_context.get_attempt_state().priority)
        if self.fail:
            raise RuntimeError("down")
        yield self.format_stream_chunk(model=self.config.id, content="ok")


async def _turn(
    router: FixedRouter,
    content: str,
    *,
    stream: bool,
    affinity_key: str | None = None,
) -> None:
    messages = [{"role": "user", "content": content}]
    options = RoutingRequestOptions(affinity_key=affinity_key) if affinity_key else None
    if stream:
        async for _ in router.stream_chat_completion("m", messages, routing_options=options):
            pass
    else:
        await router.chat_completion("m", messages, routing_options=options)


_PATHS = pytest.mark.parametrize("stream", [False, True], ids=["chat", "stream"])


@pytest.mark.unit
@pytest.mark.asyncio
@_PATHS
async def test_the_anchor_is_not_computed_inside_the_routing_transaction(monkeypatch, stream):
    """Every request's selection waits on that transaction; a whole-prompt pass does not belong in it."""

    class _Tracker(PrefillLoadTracker):
        depth = 0

        @contextlib.contextmanager
        def routing_transaction(self):
            with super().routing_transaction():
                self.depth += 1
                try:
                    yield
                finally:
                    self.depth -= 1

    tracker = _Tracker()
    depths: list[int] = []
    real_anchor = prefill_load.prompt_anchor

    def anchor(messages):
        depths.append(tracker.depth)
        return real_anchor(messages)

    monkeypatch.setattr(routers_module, "prompt_anchor", anchor)
    failing = _Capturing(_cfg("first", priority_scheduling=True), fail=True)
    answering = _Capturing(_cfg("second", priority_scheduling=True))
    router = FixedRouter()
    router._prefill_load = tracker
    router.register_route("m", [(failing, 1.0), (answering, 1.0)])
    router._select_adapter = lambda *args, **kwargs: failing  # type: ignore[assignment]

    await _turn(router, _HUGE, stream=stream)

    assert depths == [0]
    assert answering.seen == [prefill_load.PRIORITY_ELEPHANT]


@pytest.mark.unit
@pytest.mark.asyncio
@_PATHS
async def test_a_prompt_that_cannot_be_anchored_is_still_served(monkeypatch, stream):
    """The anchor is now taken while the request holds its claim and lease.

    It used to be computed before either was taken, so it must not be able to
    strand them: a failure stores the hint without an anchor instead.
    """

    def broken(messages):
        raise RuntimeError("cannot anchor")

    monkeypatch.setattr(routers_module, "prompt_anchor", broken)
    adapter = _Capturing(_cfg("sglang", priority_scheduling=True))
    router = FixedRouter()
    router.register_route("m", [(adapter, 1.0)])

    await _turn(router, _HUGE, stream=stream, affinity_key="u1")

    assert adapter.seen == [prefill_load.PRIORITY_ELEPHANT]
    assert router.prefill_load.backlog("sglang") == 0
    assert router.prefill_load._prefix_hints[("u1", "sglang")].anchor is None
    # The dispatch claim went back: the endpoint still admits.
    assert router.endpoint_health_registry.allow_request("sglang")
