"""Unit tests for serving.observability.tracked_tasks."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
from unittest.mock import AsyncMock, patch

import pytest

from serving.observability.log_handler import (
    AlertingLogHandler,
    install_alert_log_handler,
    uninstall_alert_log_handler,
)
from serving.observability.tracked_tasks import (
    _TRACKED_TASKS,
    pending_tracked_tasks,
    record_tracked_task_outcome,
    tracked_batch_task,
    tracked_task,
)

_LOGGER = "serving.observability.tracked_tasks"


@pytest.fixture(autouse=True)
def _clear_tracked_tasks():
    """Make sure module-level set starts empty for each test."""
    _TRACKED_TASKS.clear()
    yield
    _TRACKED_TASKS.clear()


async def test_tracked_task_emits_success_event(caplog: pytest.LogCaptureFixture) -> None:
    """Successful coroutine emits a tracked_task_completed event with success=True, at DEBUG."""

    async def _ok() -> None:
        await asyncio.sleep(0)

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        task = tracked_task(_ok(), name="unit_test_ok")
        await task

    matching = [r for r in caplog.records if getattr(r, "event", None) == "tracked_task_completed"]
    assert len(matching) == 1
    record = matching[0]
    assert record.task_name == "unit_test_ok"
    assert record.success is True
    assert isinstance(record.duration_ms, int)
    assert record.duration_ms >= 0
    assert record.levelno == logging.DEBUG


async def test_tracked_task_emits_failure_event(caplog: pytest.LogCaptureFixture) -> None:
    """Failing coroutine emits a tracked_task_completed event with success=False."""

    async def _fail() -> None:
        raise RuntimeError("boom")

    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        task = tracked_task(_fail(), name="unit_test_fail")
        await task  # must not raise

    matching = [r for r in caplog.records if getattr(r, "event", None) == "tracked_task_completed"]
    assert len(matching) == 1
    record = matching[0]
    assert record.task_name == "unit_test_fail"
    assert record.success is False
    assert record.error_type == "RuntimeError"
    assert "boom" in record.error
    assert record.levelno == logging.WARNING


async def test_tracked_task_no_exception_escapes() -> None:
    """Awaiting the wrapper never raises even if the inner coro fails."""

    async def _fail() -> None:
        raise ValueError("nope")

    task = tracked_task(_fail(), name="no_escape")
    # Awaiting must not raise — the wrapper swallows.
    await task
    assert task.exception() is None


async def test_tracked_task_gc_safety(caplog: pytest.LogCaptureFixture) -> None:
    """Dropping the external task reference must not cause the task to be cancelled."""
    completed = asyncio.Event()

    async def _slow() -> None:
        await asyncio.sleep(0.05)
        completed.set()

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        # Schedule and immediately discard the returned task.
        tracked_task(_slow(), name="gc_safety")
        # Force GC to prove the module-level set keeps it alive.
        gc.collect()
        await asyncio.wait_for(completed.wait(), timeout=1.0)
        # Yield once more so the done callback fires and the set is cleaned.
        await asyncio.sleep(0)

    matching = [r for r in caplog.records if getattr(r, "event", None) == "tracked_task_completed"]
    assert len(matching) == 1
    assert matching[0].success is True
    assert len(_TRACKED_TASKS) == 0


async def test_tracked_task_double_wrap_is_noop(caplog: pytest.LogCaptureFixture) -> None:
    """Wrapping a coroutine that itself was scheduled via tracked_task adds a second event but is otherwise harmless."""

    async def _inner() -> None:
        await asyncio.sleep(0)

    async def _outer() -> None:
        # Inner-as-coro is awaited inside the outer coroutine.
        await _inner()

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        task = tracked_task(_outer(), name="double_wrap")
        await task

    matching = [r for r in caplog.records if getattr(r, "event", None) == "tracked_task_completed"]
    # Exactly one outer event; the inner coroutine wasn't tracked because we only wrapped once.
    assert len(matching) == 1
    assert matching[0].task_name == "double_wrap"
    assert matching[0].success is True


@contextlib.contextmanager
def _alert_handler():
    """The alert engine's handler, on the root logger where the gateway installs it."""
    handler = AlertingLogHandler(maxsize=1_000)
    install_alert_log_handler(handler)
    try:
        yield handler
    finally:
        uninstall_alert_log_handler(handler)


def _queued(handler: AlertingLogHandler) -> list[logging.LogRecord]:
    records = []
    while not handler.queue.empty():
        records.append(handler.queue.get_nowait())
    return [r for r in records if getattr(r, "event", None) == "tracked_task_completed"]


async def _ok() -> None:
    await asyncio.sleep(0)


async def _fail() -> None:
    raise RuntimeError("store down")


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG], ids=["info", "debug"])
async def test_a_success_reaches_the_alert_engine_once_at_any_level(caplog, level) -> None:
    """At INFO the log shows no success, yet the alert engine still gets each one."""
    with _alert_handler() as handler, caplog.at_level(level, logger=_LOGGER):
        await tracked_task(_ok(), name="alert_feed_ok")

    logged = [r for r in caplog.records if getattr(r, "event", None) == "tracked_task_completed"]
    assert len(logged) == (1 if level == logging.DEBUG else 0)
    [record] = _queued(handler)
    assert (record.task_name, record.success, record.levelno) == (
        "alert_feed_ok",
        True,
        logging.DEBUG,
    )


async def test_the_failure_rate_rule_still_divides_by_every_completion(caplog) -> None:
    """Five failures in twenty tasks is 25%, under a 50% threshold.

    Had the rule seen the failures alone, it would have read them as 100% and paged.
    """
    from serving.observability.alert_config import TrackedTaskFailureRateConfig
    from serving.observability.alert_rules import TrackedTaskFailureRateRule

    rule = TrackedTaskFailureRateRule(
        TrackedTaskFailureRateConfig(
            window_sec=300, threshold_pct=50.0, min_samples=5, cooldown_sec=0
        )
    )
    with _alert_handler() as handler, caplog.at_level(logging.INFO, logger=_LOGGER):
        for i in range(20):
            await tracked_task(_fail() if i % 4 == 0 else _ok(), name="rate_rule_denominator")
    records = _queued(handler)

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        for record in records:
            await rule.on_record(record)

    assert [r.success for r in records].count(False) == 5
    assert len(records) == 20
    mock_alert.assert_not_awaited()


async def test_tracked_batch_task_reports_pending_and_records_per_item_outcomes(caplog) -> None:
    """A batched task stays visible to handoff while emitting only per-item alert events."""
    import time

    started = asyncio.Event()
    release = asyncio.Event()

    async def _batch() -> None:
        t0 = time.monotonic()
        started.set()
        await release.wait()
        record_tracked_task_outcome("batch_demo", start=t0)
        record_tracked_task_outcome("batch_demo", start=t0, error=ValueError("bad row"))
        record_tracked_task_outcome("batch_demo", start=t0)

    with _alert_handler() as handler, caplog.at_level(logging.INFO, logger=_LOGGER):
        task = tracked_batch_task(_batch(), name="batch_demo")
        await started.wait()
        assert pending_tracked_tasks() == {"batch_demo": 1}
        release.set()
        await task
        await asyncio.sleep(0)

    assert pending_tracked_tasks() == {}
    assert len(_TRACKED_TASKS) == 0
    records = _queued(handler)
    assert [(r.task_name, r.success) for r in records] == [
        ("batch_demo", True),
        ("batch_demo", False),
        ("batch_demo", True),
    ]
