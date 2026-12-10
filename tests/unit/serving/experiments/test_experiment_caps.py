"""The in-flight caps, the backoff of a failing target and the daily caps."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from serving.config.experiments import ExperimentCaps
from serving.experiments.caps import (
    BACKOFF_BASE_SECONDS,
    BACKOFF_MAX_SECONDS,
    DailyUsage,
    InFlight,
    TargetBackoff,
)
from serving.storage.experiment_store import DailySpend
from tests.fixtures.experiments import experiment


def _acquire(in_flight: InFlight, experiment_id: str = "t1", target: str = "e1", **limits):
    return in_flight.try_acquire(
        experiment_id,
        target,
        total_limit=limits.get("total", 8),
        experiment_limit=limits.get("experiment", 4),
        target_limit=limits.get("per_target"),
    )


def test_each_cap_declines_by_name_and_never_counts_a_decline():
    in_flight = InFlight()
    assert _acquire(in_flight, total=2) is None
    assert _acquire(in_flight, "t2", total=2) is None
    assert _acquire(in_flight, "t3", total=2) == "global_cap"
    assert in_flight.total == 2

    in_flight = InFlight()
    assert _acquire(in_flight, experiment=1) is None
    assert _acquire(in_flight, experiment=1) == "experiment_cap"
    assert _acquire(in_flight, "t2", experiment=1) is None
    assert in_flight.for_experiment("t1") == 1

    in_flight = InFlight()
    assert _acquire(in_flight, per_target=1) is None
    assert _acquire(in_flight, "t2", per_target=1) == "target_cap"
    assert _acquire(in_flight, "t2", "e2", per_target=1) is None
    # No target limit: only the others apply.
    assert _acquire(in_flight, "t3", "e1") is None
    assert in_flight.total == 3


def test_release_frees_the_slot_and_never_goes_negative():
    in_flight = InFlight()
    assert _acquire(in_flight, experiment=1, per_target=1) is None
    in_flight.release("t1", "e1")
    assert in_flight.total == 0
    assert in_flight.for_experiment("t1") == 0
    assert _acquire(in_flight, experiment=1, per_target=1) is None
    in_flight.release("t1", "e1")
    in_flight.release("t1", "e1")
    assert in_flight.total == 0
    assert _acquire(in_flight, experiment=1, per_target=1) is None


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_failures_double_the_wait_up_to_the_ceiling_and_a_success_clears_it():
    clock = _Clock()
    backoff = TargetBackoff(clock=clock)
    assert backoff.remaining("e1") == 0.0

    backoff.record("e1", failed=True)
    assert backoff.remaining("e1") == BACKOFF_BASE_SECONDS
    backoff.record("e1", failed=True)
    assert backoff.remaining("e1") == 2 * BACKOFF_BASE_SECONDS
    for _ in range(40):
        backoff.record("e1", failed=True)
    assert backoff.remaining("e1") == BACKOFF_MAX_SECONDS
    assert backoff.backing_off() == {"e1": BACKOFF_MAX_SECONDS}
    assert backoff.remaining("e2") == 0.0

    clock.now += BACKOFF_MAX_SECONDS
    assert backoff.remaining("e1") == 0.0
    assert backoff.backing_off() == {}

    backoff.record("e1", failed=False)
    backoff.record("e1", failed=True)
    assert backoff.remaining("e1") == BACKOFF_BASE_SECONDS


class _DayClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 6, 23, 59, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _read(
    usage: DailyUsage,
    totals: dict[str, DailySpend],
    *,
    experiments: tuple[str, ...] = ("t1", "t2"),
) -> None:
    """A read of the running *experiments*' totals, finding *totals*, with nothing written meanwhile."""
    usage.set_totals(totals, usage.mark(), experiments=experiments)


def test_daily_usage_adds_this_processs_shadows_to_the_stored_totals():
    clock = _DayClock()
    usage = DailyUsage(clock=clock)
    _read(usage, {"t1": DailySpend(cost_usd=Decimal("1.5"), copied=3)})
    usage.add_copy("t1")
    usage.add_cost("t1", 0.25)
    usage.add_cost("t1", None)
    usage.add_copy("t2")
    assert usage.spent("t1") == (Decimal("1.75"), 4)
    assert usage.spent("t2") == (Decimal(0), 1)
    assert usage.spent("t3") == (Decimal(0), 0)


def test_a_shadow_counts_until_a_read_holds_its_row():
    clock = _DayClock()
    usage = DailyUsage(clock=clock)
    usage.add_copy("t1")
    usage.add_cost("t1", 0.25)
    # Its row waits for the user's arm: a read now does not hold it.
    _read(usage, {})
    assert usage.spent("t1") == (Decimal("0.25"), 1)

    usage.add_written("t1", 0.25)
    # Written, but the last read began before: still this process's to count.
    assert usage.spent("t1") == (Decimal("0.25"), 1)
    _read(usage, {"t1": DailySpend(cost_usd=Decimal("0.25"), copied=1)})
    assert usage.spent("t1") == (Decimal("0.25"), 1)


def test_a_row_written_while_the_table_is_read_counts_twice_until_the_next_read():
    clock = _DayClock()
    usage = DailyUsage(clock=clock)
    usage.add_copy("t1")
    mark = usage.mark()
    usage.add_written("t1", None)
    # The read saw the row, which was written after its mark.
    usage.set_totals({"t1": DailySpend(cost_usd=Decimal(0), copied=1)}, mark, experiments=["t1"])
    assert usage.spent("t1") == (Decimal(0), 2)
    _read(usage, {"t1": DailySpend(cost_usd=Decimal(0), copied=1)})
    assert usage.spent("t1") == (Decimal(0), 1)


def test_a_shadow_whose_row_is_never_written_counts_all_day():
    clock = _DayClock()
    clock.now = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
    usage = DailyUsage(clock=clock)
    usage.add_copy("t1")
    usage.add_cost("t1", 0.5)
    for _ in range(3):
        clock.now += timedelta(hours=4)
        _read(usage, {})
    assert usage.spent("t1") == (Decimal("0.5"), 1)


def test_daily_usage_starts_over_at_midnight_and_ignores_yesterdays_totals():
    clock = _DayClock()
    usage = DailyUsage(clock=clock)
    usage.add_copy("t1")
    mark = usage.mark()
    clock.now += timedelta(minutes=2)
    assert usage.spent("t1") == (Decimal(0), 0)
    usage.set_totals({"t1": DailySpend(cost_usd=Decimal(9), copied=9)}, mark, experiments=["t1"])
    assert usage.spent("t1") == (Decimal(0), 0)


def test_a_shadow_counts_toward_the_day_its_row_is_dated():
    clock = _DayClock()
    usage = DailyUsage(clock=clock)
    today = clock.now.date()
    yesterday = today - timedelta(days=1)
    usage.add_copy("t1", day=yesterday)
    usage.add_cost("t1", 1, day=yesterday)
    assert usage.spent("t1") == (Decimal(0), 0)

    usage.add_copy("t1", day=today)
    # A row of yesterday's, written today: today's totals never held its shadow.
    usage.add_written("t1", 1, day=yesterday)
    _read(usage, {})
    assert usage.spent("t1") == (Decimal(0), 1)


def test_an_experiment_left_out_of_a_read_keeps_what_its_last_read_found():
    clock = _DayClock()
    usage = DailyUsage(clock=clock)
    # Two shadows of this process's, both written; the table holds three more.
    for _ in range(2):
        usage.add_copy("t1")
        usage.add_written("t1", None)
    _read(usage, {"t1": DailySpend(cost_usd=Decimal(0), copied=5)}, experiments=("t1",))
    assert usage.spent("t1") == (Decimal(0), 5)
    # t1 stops: later reads cover only the experiments still running.
    _read(usage, {}, experiments=("t2",))
    _read(usage, {}, experiments=())
    assert usage.spent("t1") == (Decimal(0), 5)


def test_an_experiment_a_read_finds_no_rows_for_has_none():
    clock = _DayClock()
    usage = DailyUsage(clock=clock)
    _read(usage, {"t1": DailySpend(cost_usd=Decimal(1), copied=5)}, experiments=("t1",))
    # Its results were deleted since.
    _read(usage, {}, experiments=("t1",))
    assert usage.spent("t1") == (Decimal(0), 0)


def test_the_daily_caps_are_reached_at_their_limit():
    clock = _DayClock()
    usage = DailyUsage(clock=clock)
    value = experiment(
        experiment_id="t1", caps=ExperimentCaps(daily_budget_usd=1.0, daily_requests=None)
    )
    assert usage.exhausted(value) is None
    usage.add_cost("t1", Decimal("0.99"))
    assert usage.exhausted(value) is None
    usage.add_cost("t1", Decimal("0.01"))
    assert usage.exhausted(value) == "daily_budget"

    by_count = dataclasses.replace(
        value, caps=ExperimentCaps(daily_budget_usd=None, daily_requests=2)
    )
    usage = DailyUsage(clock=clock)
    usage.add_copy("t1")
    assert usage.exhausted(by_count) is None
    usage.add_copy("t1")
    assert usage.exhausted(by_count) == "daily_requests"

    uncapped = dataclasses.replace(
        value, caps=ExperimentCaps(daily_budget_usd=None, daily_requests=None)
    )
    usage.add_cost("t1", 1000)
    assert usage.exhausted(uncapped) is None
