"""Verify completions.py call-sites use tracked_task with the right names."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

_OUTCOMES = [
    pytest.param(None, True, None, id="success"),
    pytest.param(RuntimeError("store down"), False, "RuntimeError", id="failure"),
]


@pytest.mark.parametrize(("side_effect", "success", "error_type"), _OUTCOMES)
async def test_schedule_db_log_emits_tracked_task_completed(
    caplog: pytest.LogCaptureFixture, side_effect, success, error_type
) -> None:
    """The DB-log call-site emits a request_log event, a failure when log_request raises."""
    from serving.observability.tracked_tasks import _TRACKED_TASKS
    from serving.servers.routers.completions_logging import CompletionsLogger

    _TRACKED_TASKS.clear()
    log_store = MagicMock()
    log_store.log_request = AsyncMock(return_value=None, side_effect=side_effect)

    cl = CompletionsLogger(log_store=log_store)

    with caplog.at_level(logging.DEBUG, logger="serving.observability.tracked_tasks"):
        cl.schedule_log("req-1", {"foo": "bar"})
        # Drain the queued row through the worker.
        await cl.stop()

    matching = [
        r
        for r in caplog.records
        if getattr(r, "event", None) == "tracked_task_completed"
        and getattr(r, "task_name", None) == "request_log"
    ]
    assert len(matching) == 1
    assert matching[0].success is success
    assert getattr(matching[0], "error_type", None) == error_type
    log_store.log_request.assert_awaited_once_with(foo="bar")


def _make_cost_tracker(op_store):
    from serving.servers.routers.completions_cost import CostTracker, PricingLookup
    from serving.servers.routers.routing_info import Pricing

    pricing_lookup = MagicMock(spec=PricingLookup)
    pricing_lookup.for_routing.return_value = Pricing(prompt_price=1.0, completion_price=2.0)
    return CostTracker(op_store=op_store, pricing=pricing_lookup)


def _routing_for_cost(provider: str = "openai"):
    from serving.servers.routers.routing_info import RoutingInfo

    return RoutingInfo(request_id="req-x", model="m", provider=provider)


@pytest.mark.parametrize(("side_effect", "success", "error_type"), _OUTCOMES)
async def test_schedule_cost_increment_emits_tracked_task_completed(
    caplog: pytest.LogCaptureFixture, side_effect, success, error_type
) -> None:
    """The cost-increment call-site emits a cost_increment event, a failure when it raises."""
    from serving.observability.tracked_tasks import _TRACKED_TASKS

    _TRACKED_TASKS.clear()
    op_store = MagicMock()
    op_store.increment_user_cost = AsyncMock(return_value=None, side_effect=side_effect)
    tracker = _make_cost_tracker(op_store)

    with caplog.at_level(logging.DEBUG, logger="serving.observability.tracked_tasks"):
        await tracker.schedule_increment(
            user_id="user-1",
            routing=_routing_for_cost(),
            prompt_tokens=100,
            completion_tokens=50,
        )
        await asyncio.gather(*list(_TRACKED_TASKS), return_exceptions=True)

    matching = [
        r
        for r in caplog.records
        if getattr(r, "event", None) == "tracked_task_completed"
        and getattr(r, "task_name", None) == "cost_increment"
    ]
    assert len(matching) == 1
    assert matching[0].success is success
    assert getattr(matching[0], "error_type", None) == error_type
    op_store.increment_user_cost.assert_awaited_once()


async def test_schedule_cost_increment_skipped_when_zero_cost() -> None:
    """Zero-cost requests do not schedule any background work."""
    from serving.observability.tracked_tasks import _TRACKED_TASKS
    from serving.servers.routers.completions_cost import CostTracker, PricingLookup
    from serving.servers.routers.routing_info import Pricing

    _TRACKED_TASKS.clear()
    op_store = MagicMock()
    op_store.increment_user_cost = AsyncMock()

    pricing_lookup = MagicMock(spec=PricingLookup)
    pricing_lookup.for_routing.return_value = Pricing(prompt_price=0.0, completion_price=0.0)
    tracker = CostTracker(op_store=op_store, pricing=pricing_lookup)

    await tracker.schedule_increment(
        user_id="user-2",
        routing=_routing_for_cost(),
        prompt_tokens=1,
        completion_tokens=0,
    )
    assert len(_TRACKED_TASKS) == 0
    op_store.increment_user_cost.assert_not_awaited()
