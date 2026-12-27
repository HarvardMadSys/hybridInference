"""Contract tests for routing observability protocols and task tracking."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from routing.dependencies import RouterBuildDependencies
from routing.endpoint_health import (
    _ALERT_TASKS,
    EndpointHealthRegistry,
    _CircuitBreaker,
    _CircuitState,
)
from routing.observability import (
    CircuitAlertPolicy,
    EndpointHealthAlertSink,
    NullHealthAlertSink,
    noop_task_tracker,
)
from routing.routewise.hedging import HedgedAdapter, _safe_aclose
from routing.strategies import build_router
from serving.observability.routing_sink import ServingHealthAlertSink
from tests.fixtures.routing_observability import RecordingHealthAlertSink

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


@pytest.mark.unit
def test_alert_sinks_satisfy_protocol() -> None:
    null_sink = NullHealthAlertSink()
    serving_sink = ServingHealthAlertSink()
    recording_sink = RecordingHealthAlertSink()

    assert isinstance(null_sink, EndpointHealthAlertSink)
    assert isinstance(serving_sink, EndpointHealthAlertSink)
    assert isinstance(recording_sink, EndpointHealthAlertSink)
    assert null_sink.circuit_policy() == CircuitAlertPolicy()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_null_sink_report_transition_returns_false() -> None:
    sink = NullHealthAlertSink()
    sink.interrupt_settle("circuit_open:ep")
    sink.record_suppressed("circuit_open:ep", reason="rate_limited", title="t", context={})
    delivered = await sink.report_transition(
        key="circuit_open:ep",
        breached=True,
        title="t",
        context=dict,
        cooldown_sec=300.0,
    )
    assert delivered is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_interrupt_settle_runs_synchronously_before_suppression_gate() -> None:
    sink = RecordingHealthAlertSink(policy=CircuitAlertPolicy(enabled=False))
    cb = _CircuitBreaker(
        provider="ep:1",
        failure_threshold=1,
        min_availability=0.0,
        alert_sink=sink,
    )

    cb.on_failure(reason="upstream_500")

    assert cb.state == _CircuitState.OPEN
    assert sink.interrupted_settles == ["circuit_open:ep:1"]
    assert len(sink.suppressed) == 1
    assert sink.suppressed[0]["key"] == "circuit_open:ep:1"
    assert sink.suppressed[0]["reason"] == "policy_disabled"
    assert sink.transitions == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_endpoint_health_tracks_alert_tasks_and_records_throttled_auth() -> None:
    class _AuthErr(Exception):
        status = 401

    sink = RecordingHealthAlertSink()
    tracked: list[tuple[asyncio.Task[object], str]] = []

    def tracker(task: asyncio.Task[object], *, name: str = "") -> asyncio.Task[object]:
        tracked.append((task, name))
        return task

    registry = EndpointHealthRegistry(alert_sink=sink, task_tracker=tracker)
    registry.record_failure("ep:local-8002", reason="stream_exception", exc=_AuthErr("401"))
    registry.record_failure("ep:local-8002", reason="stream_exception", exc=_AuthErr("401"))
    if _ALERT_TASKS:
        await asyncio.gather(*list(_ALERT_TASKS), return_exceptions=True)

    assert len(sink.firing_transitions()) == 1
    assert sink.firing_transitions()[0]["key"] == "upstream_auth:ep:local-8002"
    assert len(sink.suppressed) == 1
    assert sink.suppressed[0]["key"] == "upstream_auth:ep:local-8002"
    assert sink.suppressed[0]["reason"] == "rate_limited"
    assert [name for _, name in tracked] == ["alert_send"]


@pytest.mark.unit
def test_task_tracker_threads_through_build_router() -> None:
    def tracker(task: asyncio.Task[object], *, name: str = "") -> asyncio.Task[object]:
        return task

    deps = RouterBuildDependencies(
        health_registry=EndpointHealthRegistry(),
        task_tracker=tracker,
    )
    rw = build_router("routewise", {}, dependencies=deps)
    assert rw._task_tracker is tracker

    nimbus = build_router(
        "nimbus",
        {"cloud_ttft": {"fixed_ms": 100.0, "per_input_token_ms": 0.1}, "routewise": {}},
        dependencies=deps,
    )
    assert nimbus._task_tracker is tracker


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hedged_adapter_and_safe_aclose_use_injected_task_tracker() -> None:
    tracked_names: list[str] = []

    def tracker(task: asyncio.Task[object], *, name: str = "") -> asyncio.Task[object]:
        tracked_names.append(name)
        return task

    async def _gen() -> AsyncGenerator[str, None]:
        yield "chunk"

    gen = _gen()
    await _safe_aclose(gen, task_tracker=tracker)
    assert tracked_names == ["hedge_cleanup"]

    # Also verify HedgedAdapter tracks primary loser background cleanup.
    tracked_names.clear()
    fake_adapter = SimpleNamespace(
        config=SimpleNamespace(provider="p", endpoint_id="m:p", base_url="http://example.test/v1")
    )
    released = False

    def _release() -> None:
        nonlocal released
        released = True

    hedged = HedgedAdapter(
        primary=fake_adapter,  # type: ignore[arg-type]
        event_sink=EndpointHealthRegistry(),
        hedge_checkpoints_sec=(0.01,),
        checkpoint_backup_selector=lambda _e, _t: None,
        primary_release_handoff=lambda: _release,
        task_tracker=tracker,
    )
    loser_gen = _gen()
    hedged._schedule_stream_primary_cleanup(loser_gen, None)
    assert hedged._stream_primary_cleanup_task is not None
    await hedged._stream_primary_cleanup_task
    assert released is True
    assert tracked_names == ["hedge_cleanup", "hedge_cleanup"]
    assert noop_task_tracker is not tracker
