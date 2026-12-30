"""The spend ledger: in-flight reservations, and costs not yet in the counters.

Two properties carry the quota's correctness:

- requests admitted at the same time cannot all fit into one remaining budget
  (each reserves its estimate atomically with its check, and gives it back when
  it ends), and
- a cost recorded but not yet written to the counters -- the writer coalesces
  them -- still counts against the quota, until its write is confirmed and
  for any gate whose read may predate that.

And the writes stay exact: every recorded cost is written once, never lost to
coalescing, a failure or a shutdown, never applied twice.
"""

from __future__ import annotations

import asyncio
import time
import types
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from serving import spend_ledger
from serving.quota import ESTIMATED_REQUEST_COST_USD
from serving.spend_ledger import (
    LANDED_WINDOW_SECONDS,
    SpendCheck,
    SpendLedger,
    counted_amount,
    flush_all,
    ledger_for,
    utc_day,
)
from serving.storage.base import CostIncrement, CostWriteOutcomeUnknown
from serving.utils import context as req_ctx

pytestmark = pytest.mark.asyncio


class _Clock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    """The ledger's clock only: the event loop keeps the real one."""
    clock = _Clock()
    monkeypatch.setattr(spend_ledger, "time", types.SimpleNamespace(monotonic=clock))
    return clock


def _check(ledger: SpendLedger, **overrides: Any) -> SpendCheck:
    fields: dict[str, Any] = {
        "ledger": ledger,
        "user_id": "u1",
        "key_id": None,
        "read_at": time.monotonic(),
        "account_quota_usd": 1.0,
        "account_spent_usd": 0.0,
    }
    fields.update(overrides)
    return SpendCheck(**fields)


class _AtomicStore:
    """A store that applies batches atomically, like the PostgreSQL one."""

    atomic_cost_increments = True

    def __init__(self) -> None:
        self.batches: list[list[CostIncrement]] = []
        self.fail_next: list[BaseException] = []
        self.gate: asyncio.Event | None = None
        self.in_flight = 0
        self.max_in_flight = 0

    async def increment_user_costs(self, increments: list[CostIncrement]) -> None:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.gate is not None:
                await self.gate.wait()
            if self.fail_next:
                raise self.fail_next.pop(0)
            self.batches.append(list(increments))
        finally:
            self.in_flight -= 1

    def totals(self) -> dict[tuple[str, int | None, str], tuple[Decimal, int]]:
        out: dict[tuple[str, int | None, str], tuple[Decimal, int]] = {}
        for batch in self.batches:
            for inc in batch:
                key = (inc.user_id, inc.api_key_id, inc.day)
                cost, requests = out.get(key, (Decimal(0), 0))
                out[key] = (cost + Decimal(inc.cost_usd), requests + inc.requests)
        return out


# -- reservations ----------------------------------------------------------------


async def test_concurrent_admissions_cannot_share_one_remaining_budget():
    ledger = SpendLedger(object())
    # $0.055 left: the estimate is $0.01, so five fit and the sixth does not.
    checks = [_check(ledger, account_quota_usd=0.055) for _ in range(6)]

    outcomes = [check.admit() for check in checks]

    admitted = [reservation for reservation, refusal in outcomes if reservation]
    refused = [refusal for reservation, refusal in outcomes if refusal]
    assert len(admitted) == 5
    assert len(refused) == 1
    assert (refused[0].scope, refused[0].window) == ("account", "day")
    assert refused[0].spent_usd == pytest.approx(5 * ESTIMATED_REQUEST_COST_USD)


async def test_a_released_reservation_frees_its_share_once():
    ledger = SpendLedger(object())
    first, _ = _check(ledger, account_quota_usd=0.015).admit()
    assert first is not None
    assert _check(ledger, account_quota_usd=0.015).refusal() is not None

    first.release()
    first.release()  # idempotent: does not free someone else's share

    assert _check(ledger, account_quota_usd=0.015).refusal() is None
    assert ledger._reserved_users == {}


async def test_a_lone_request_is_answered_exactly_as_before():
    """Nothing in flight, nothing unwritten: the gate's own arithmetic, unchanged."""
    ledger = SpendLedger(object())

    assert _check(ledger, account_quota_usd=1.0, account_spent_usd=0.99).refusal() is None
    refusal = _check(ledger, account_quota_usd=1.0, account_spent_usd=0.995).refusal()
    assert refusal is not None
    assert refusal.spent_usd == pytest.approx(0.995)


async def test_reservations_count_against_the_key_budget_and_the_month():
    ledger = SpendLedger(object())
    held, _ = _check(ledger, key_id=7).admit()
    assert held is not None

    same_key = _check(ledger, key_id=7, key_budget_daily_usd=0.015)
    other_key = _check(ledger, key_id=8, key_budget_daily_usd=0.015)
    month = _check(ledger, account_quota_monthly_usd=0.015)

    assert same_key.refusal().scope == "key"
    assert other_key.refusal() is None or other_key.refusal().scope != "key"
    assert month.refusal().window == "month"


async def test_a_check_without_a_ledger_only_checks():
    check = _check(None, account_quota_usd=0.005)

    reservation, refusal = check.admit()

    assert reservation is None
    assert refusal is not None


# -- costs recorded, not yet written ------------------------------------------------


async def test_an_unwritten_cost_counts_until_its_write_is_confirmed():
    store = _AtomicStore()
    store.gate = asyncio.Event()
    ledger = SpendLedger(store)

    ledger.record("u1", 0.5, api_key_id=7)
    await asyncio.sleep(0)  # the write is in flight, blocked

    check = _check(ledger, account_quota_usd=1.0, account_spent_usd=0.495)
    assert check.refusal() is not None  # 0.495 + 0.5 unwritten + 0.01 > 1.0
    key_check = _check(ledger, key_id=7, key_budget_daily_usd=0.5, account_quota_usd=100.0)
    assert key_check.refusal().scope == "key"

    store.gate.set()
    assert await ledger.flush()
    # A gate that reads the counters now sees the cost there instead.
    later = _check(ledger, account_quota_usd=1.0, account_spent_usd=0.995 - 0.5)
    assert later.refusal() is None
    assert ledger._unconfirmed == {}


async def test_a_write_confirmed_after_a_gate_began_reading_still_counts_for_it(clock):
    """The gate's read may predate the write: counted again, never missed."""
    store = _AtomicStore()
    ledger = SpendLedger(store)
    read_before = _check(ledger, account_quota_usd=0.505, read_at=clock.now)

    clock.now += 1
    ledger.record("u1", 0.5)
    assert await ledger.flush()

    assert read_before.refusal() is not None  # 0 read + 0.5 confirmed after + 0.01
    clock.now += 1
    read_after = _check(ledger, account_quota_usd=0.505, read_at=clock.now)
    assert read_after.refusal() is None  # the 0.5 is in what this one read


async def test_confirmed_writes_are_kept_only_for_the_window(clock):
    store = _AtomicStore()
    ledger = SpendLedger(store)
    ledger.record("u1", 0.5)
    assert await ledger.flush()
    assert len(ledger._landed) == 1

    clock.now += LANDED_WINDOW_SECONDS + 1
    _check(ledger).refusal()

    assert len(ledger._landed) == 0


async def test_another_days_cost_counts_for_the_month_only(monkeypatch):
    ledger = SpendLedger(_AtomicStore())
    day = utc_day()
    other_day = day[:8] + ("02" if day[8:] != "02" else "03")
    ledger._unconfirmed["u1"] = {(None, other_day, None): spend_ledger._Unconfirmed(0.5, 1)}

    assert _check(ledger, account_quota_usd=0.1).refusal() is None
    month = _check(ledger, account_quota_usd=10.0, account_quota_monthly_usd=0.1)
    assert month.refusal().window == "month"


# -- the writer --------------------------------------------------------------------


async def test_costs_recorded_during_a_write_go_out_coalesced_in_the_next():
    store = _AtomicStore()
    store.gate = asyncio.Event()
    ledger = SpendLedger(store)
    costs = [0.0000123456, 0.0000025, 0.25, 0.0004999, 0.1]

    ledger.record("u1", costs[0], api_key_id=7)
    await asyncio.sleep(0)  # first write in flight with one cost
    for cost in costs[1:]:
        ledger.record("u1", cost, api_key_id=7)
    ledger.record("u2", 0.3)
    store.gate.set()
    assert await ledger.flush()

    assert len(store.batches) == 2
    assert store.max_in_flight == 1
    coalesced = {(inc.user_id, inc.api_key_id): inc for inc in store.batches[1]}
    assert coalesced[("u1", 7)].requests == len(costs) - 1
    # Exactly what the separate increments would have added, each rounded
    # to the counter's six places on its own.
    assert store.totals()[("u1", 7, utc_day())] == (
        sum(counted_amount(cost) for cost in costs),
        len(costs),
    )
    assert store.totals()[("u2", None, utc_day())] == (Decimal("0.300000"), 1)


async def test_a_failed_write_is_retried_and_counted_meanwhile():
    store = _AtomicStore()
    store.fail_next = [ConnectionError("db down")]
    ledger = SpendLedger(store)

    task = ledger.record("u1", 0.5)
    await asyncio.wait({task})

    assert store.batches == []
    assert ledger._retry is not None  # backing off, not hammering
    assert _check(ledger, account_quota_usd=0.505).refusal() is not None
    assert await ledger.flush()
    assert store.totals() == {("u1", None, utc_day()): (Decimal("0.500000"), 1)}


async def test_a_flush_that_runs_out_of_time_leaves_the_retry_armed():
    store = _AtomicStore()
    store.fail_next = [ConnectionError("db down")]
    ledger = SpendLedger(store)
    await asyncio.wait({ledger.record("u1", 0.5)})

    assert not await ledger.flush(timeout=0.02)

    assert ledger._retry is not None  # nothing else would write it
    assert await ledger.flush()


async def test_an_unknown_outcome_is_not_written_again_but_still_counted(caplog):
    store = _AtomicStore()
    store.fail_next = [CostWriteOutcomeUnknown(42)]
    ledger = SpendLedger(store)

    await asyncio.wait({ledger.record("u1", 0.5)})

    assert await ledger.flush()
    assert store.batches == []  # never written twice
    assert _check(ledger, account_quota_usd=0.505).refusal() is not None
    assert ledger.unwritten() == (pytest.approx(0.5), 1)
    assert any(getattr(r, "xid", None) == 42 for r in caplog.records)


async def test_flush_all_reports_what_it_could_not_write(caplog):
    store = _AtomicStore()
    store.fail_next = [ConnectionError("down")] * 100
    ledger = ledger_for(store)
    ledger.record("u1", 0.5)

    await flush_all(timeout=0.2)

    assert ledger.unwritten() == (pytest.approx(0.5), 1)
    assert any(
        getattr(r, "event", None) == "cost_counter_unwritten_at_shutdown" for r in caplog.records
    )


async def test_zero_and_unattributed_costs_are_not_recorded():
    ledger = SpendLedger(_AtomicStore())

    assert ledger.record("u1", 0.0) is None
    assert ledger.record("", 0.5) is None
    assert ledger.record("u1", float("nan")) is None
    assert ledger._pending == {}


# -- an entry the counters refuse ------------------------------------------------

#: The most a ``DECIMAL(12, 6)`` counter holds.
_COUNTER_MAX = Decimal("999999.999999")


class _Counters:
    """An atomic store that behaves like PostgreSQL's ``DECIMAL(12, 6)`` counters.

    The batch is one statement: when any counter would overflow, all of it
    fails, with the error asyncpg raises for that (SQLSTATE 22003).
    """

    atomic_cost_increments = True

    def __init__(self) -> None:
        self.counters: dict[tuple[str, str], Decimal] = {}
        self.calls = 0
        self.down = 0

    async def increment_user_costs(self, increments: list[CostIncrement]) -> None:
        self.calls += 1
        if self.down:
            self.down -= 1
            raise ConnectionRefusedError("database restarting")
        staged = dict(self.counters)
        for inc in increments:
            key = (inc.user_id, inc.day)
            staged[key] = staged.get(key, Decimal(0)) + Decimal(inc.cost_usd)
            if staged[key] > _COUNTER_MAX:
                raise asyncpg.exceptions.NumericValueOutOfRangeError("numeric field overflow")
        self.counters = staged


@pytest.fixture
def alerts(monkeypatch) -> list[tuple[str, dict[str, Any], str]]:
    """The alerts the ledger sends, as (title, context, dedupe key)."""
    sent: list[tuple[str, dict[str, Any], str]] = []

    def alert_slack(severity, title, context, *, dedupe_key, cooldown_sec):
        sent.append((title, context, dedupe_key))

    module = types.SimpleNamespace(
        AlertSeverity=types.SimpleNamespace(ERROR="error"), alert_slack=alert_slack
    )
    monkeypatch.setattr(spend_ledger, "_send_alert", lambda send: send(module))
    return sent


async def test_an_entry_the_counters_refuse_does_not_hold_back_anyone_elses(caplog, alerts):
    store = _Counters()
    # This account's counter is all but full: its next cost overflows it.
    store.counters[("full", utc_day())] = _COUNTER_MAX - Decimal("0.5")
    ledger = SpendLedger(store)

    ledger.record("full", 0.75)
    for index in range(50):
        ledger.record(f"user-{index}", 0.01)
    assert await ledger.flush(timeout=5)

    written = {user for user, _ in store.counters if user.startswith("user-")}
    assert len(written) == 50
    # Set aside, not written again and again with everyone else's.
    assert ledger._pending == {}
    assert ledger._retry is None
    assert ledger.unwritten() == (pytest.approx(0.75), 1)
    # Still counted against its quota in this process.
    assert _check(ledger, user_id="full", account_quota_usd=0.755).refusal() is not None
    refused = [
        r for r in caplog.records if getattr(r, "event", None) == "cost_counter_write_refused"
    ]
    assert [entry["user_id"] for entry in refused[0].entries] == ["full"]
    assert refused[0].entries[0]["sqlstate"] == "22003"
    assert [key for _, _, key in alerts] == ["cost_counter_write_refused"]


async def test_one_refused_entry_on_its_own_is_set_aside_at_once(alerts):
    store = _Counters()
    store.counters[("full", utc_day())] = _COUNTER_MAX
    ledger = SpendLedger(store)

    await asyncio.wait({ledger.record("full", 0.25)})

    assert store.calls == 1
    assert ledger._pending == {}
    assert ledger._retry is None
    assert ledger.unwritten() == (pytest.approx(0.25), 1)
    assert len(alerts) == 1


async def test_an_unexplained_batch_failure_still_lets_the_others_through():
    """A store error that names no cause: the others go in, the entry is retried."""
    store = _AtomicStore()
    batches_seen: list[int] = []

    async def increment(increments: list[CostIncrement]) -> None:
        batches_seen.append(len(increments))
        if any(inc.user_id == "odd" for inc in increments):
            raise RuntimeError("something about this entry")
        store.batches.append(list(increments))

    store.increment_user_costs = increment  # type: ignore[method-assign]
    ledger = SpendLedger(store)
    ledger.record("odd", 0.5)
    for index in range(10):
        ledger.record(f"user-{index}", 0.01)

    assert not await ledger.flush(timeout=0.2)

    assert {inc.user_id for batch in store.batches for inc in batch} == {
        f"user-{index}" for index in range(10)
    }
    # Not refused for its values, as far as anyone can tell: kept for a retry.
    assert list(ledger._pending) == [("odd", None, utc_day(), None)]
    assert ledger._refused == []


async def test_a_cost_beyond_any_real_request_is_recorded_as_the_ceiling(caplog, alerts):
    ledger = SpendLedger(_AtomicStore())

    ledger.record("u1", 2_000_000.0)
    ledger.record("u2", float("inf"))

    ceiling = spend_ledger.MAX_REQUEST_COST_USD
    day = utc_day()
    assert ledger._pending[("u1", None, day, None)].cost == ceiling
    assert ledger._pending[("u2", None, day, None)].counted == counted_amount(ceiling)
    assert [
        r.user_id
        for r in caplog.records
        if getattr(r, "event", None) == "cost_above_request_ceiling"
    ] == ["u1", "u2"]
    assert len(alerts) == 2
    assert await ledger.flush()


async def test_one_ledger_per_store():
    first, second = _AtomicStore(), _AtomicStore()

    assert ledger_for(first) is ledger_for(first)
    assert ledger_for(first) is not ledger_for(second)
    assert ledger_for(None) is None


async def test_the_ledger_pages_through_alert_slack_under_a_catalogued_type(monkeypatch):
    from serving.observability import alerts as alerts_module
    from serving.observability.alert_types import alert_type_of, get_alert_type

    alert_slack = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts_module, "alert_slack", alert_slack)
    ledger = SpendLedger(_AtomicStore())

    ledger.record("u1", 2_000_000.0)
    await asyncio.gather(*spend_ledger._ALERTS)

    alert_slack.assert_awaited_once()
    key = alert_slack.await_args.kwargs["dedupe_key"]
    assert get_alert_type(alert_type_of(key)) is not None
    assert await ledger.flush()


async def test_project_cost_keeps_attribution_through_the_coalesced_writer():
    from serving.utils import context as req_ctx

    store = _AtomicStore()
    store.gate = asyncio.Event()
    ledger = SpendLedger(store)
    req_ctx.update({req_ctx.PROJECT_ID: "proj_shared"})
    ledger.record("u1", 0.02, api_key_id=1)
    req_ctx.reset_request_scope()
    check = _check(ledger, key_id=2, project_id="proj_shared", project_budget_daily_usd=0.025)
    assert check.refusal().scope == "project"
    assert (
        _check(ledger, key_id=3, project_id="proj_other", project_budget_daily_usd=0.025).refusal()
        is None
    )
    store.gate.set()
    assert await ledger.flush()
    increment = store.batches[0][0]
    assert increment.project_id == "proj_shared"
    assert check.refusal().scope == "project"


async def test_project_headroom_caps_a_large_reservation():
    from decimal import Decimal

    ledger = SpendLedger(object())
    check = _check(
        ledger, key_id=1, project_id="proj_headroom", project_budget_daily_usd=Decimal("0.03")
    )
    reservation, refusal = ledger.admit(check, amount=1.0)
    assert refusal is None
    assert reservation.amount == pytest.approx(0.03)
    assert (
        _check(
            ledger, key_id=2, project_id="proj_headroom", project_budget_daily_usd=Decimal("0.03")
        )
        .refusal()
        .scope
        == "project"
    )
    reservation.release()


# -- what a release handoff reads ---------------------------------------------------


async def test_a_handoff_sees_written_costs_as_confirmed_and_nothing_charged_as_nothing():
    ledger = SpendLedger(_AtomicStore())
    assert ledger.record("u1", 0.0) is None  # a request that cost nothing
    assert ledger.handoff_report()["confirmed"] is True

    ledger.record("u1", 0.5)
    report = ledger.handoff_report()
    assert (report["finished"], report["confirmed"], report["owed_requests"]) == (False, True, 1)
    assert await ledger.flush()
    report = ledger.handoff_report()
    assert (report["finished"], report["confirmed"]) == (True, True)


async def test_a_handoff_sees_an_unknown_outcome_as_unconfirmed_for_good():
    store = _AtomicStore()
    store.fail_next = [CostWriteOutcomeUnknown(42)]
    ledger = SpendLedger(store)
    await asyncio.wait({ledger.record("u1", 0.5)})
    assert await ledger.flush()

    report = ledger.handoff_report()
    assert report["finished"] is True  # nothing left to write: waiting changes nothing
    assert report["confirmed"] is False
    assert (report["unconfirmed_requests"], report["unconfirmed_usd"]) == (1, 0.5)


async def test_a_handoff_sees_a_refused_cost_as_unconfirmed(alerts):
    store = _Counters()
    store.counters[("full", utc_day())] = _COUNTER_MAX
    ledger = SpendLedger(store)
    await asyncio.wait({ledger.record("full", 0.25)})

    report = ledger.handoff_report()
    assert (report["finished"], report["confirmed"]) == (True, False)
    assert (report["refused_requests"], report["unconfirmed_usd"]) == (1, 0.25)


# -- what a report of the spend counts (serving.servers.usage_billing) -------------


async def test_recorded_costs_are_the_costs_the_counters_may_not_show_yet():
    from serving.utils import context as req_ctx

    store = _AtomicStore()
    store.gate = asyncio.Event()
    ledger = SpendLedger(store)
    req_ctx.update({req_ctx.PROJECT_ID: "proj_a"})
    ledger.record("u1", 0.5, api_key_id=7)
    req_ctx.reset_request_scope()
    ledger.record("u1", 0.25)
    ledger.record("someone-else", 9.0)
    await asyncio.sleep(0)  # the write is in flight, blocked

    check = _check(ledger, key_id=7, project_id="proj_a")

    # The account's day and month, the key's, the project's.
    assert ledger.recorded_costs(check) == (0.75, 0.75, 0.5, 0.5, 0.5, 0.5)
    store.gate.set()
    assert await ledger.flush()


async def test_recorded_costs_leave_out_what_requests_in_flight_reserve():
    ledger = SpendLedger(object())
    reservation, refusal = _check(ledger, key_id=7, account_quota_usd=100.0).admit(2.0)
    assert reservation is not None and refusal is None

    assert ledger.recorded_costs(_check(ledger, key_id=7)) == (0.0,) * 6
    # The gate counts the estimate; a report of the spend does not.
    assert _check(ledger, account_quota_usd=2.005, key_id=7).refusal() is not None
    reservation.release()


async def test_recorded_costs_count_a_write_confirmed_after_the_read(clock):
    store = _AtomicStore()
    ledger = SpendLedger(store)
    read_before = _check(ledger, read_at=clock.now)

    clock.now += 1
    ledger.record("u1", 0.5)
    assert await ledger.flush()

    assert ledger.recorded_costs(read_before)[:2] == (0.5, 0.5)
    clock.now += 1
    # A read taken after the write landed has the cost in the counters already.
    assert ledger.recorded_costs(_check(ledger, read_at=clock.now)) == (0.0,) * 6


async def test_recorded_costs_of_a_long_stream_keep_every_write_since_its_read(clock):
    store = _AtomicStore()
    ledger = SpendLedger(store)
    ledger.record("u1", 9.0)  # in what the stream's gate reads
    assert await ledger.flush()
    clock.now += 1
    stream = _check(
        ledger, key_id=7, project_id="proj_a", account_quota_usd=100.0, read_at=clock.now
    )
    reservation, _ = stream.admit()
    clock.now += 1
    with req_ctx.push(**{req_ctx.PROJECT_ID: "proj_a"}):
        ledger.record("u1", 0.5, api_key_id=7)
    ledger.record("u1", 0.25)
    ledger.record("someone-else", 9.0)
    assert await ledger.flush()

    clock.now += LANDED_WINDOW_SECONDS + 1
    ledger.record("u1", 0.125)
    assert await ledger.flush()

    assert len(ledger._landed) == 1  # the writes themselves are not kept for it
    assert ledger.recorded_costs(stream) == (0.875, 0.875, 0.5, 0.5, 0.5, 0.5)
    # A request admitted now has them in the counters it read.
    assert ledger.recorded_costs(_check(ledger, read_at=clock.now + 1)) == (0.0,) * 6
    reservation.release()
    assert ledger._open_reads == {}


async def test_requests_admitted_on_one_read_keep_its_costs_until_the_last_ends(clock):
    store = _AtomicStore()
    ledger = SpendLedger(store)
    check = _check(ledger, read_at=clock.now)
    first, _ = check.admit()
    second, _ = check.admit()
    ledger.record("u1", 0.5)
    assert await ledger.flush()
    clock.now += LANDED_WINDOW_SECONDS + 1

    first.release()

    assert ledger.recorded_costs(check)[0] == 0.5
    second.release()
    assert ledger._open_reads == {}


async def test_post_write_burst_coalesces_and_flush_wakes_immediately(monkeypatch):
    monkeypatch.setattr(spend_ledger, "_WRITE_COALESCE_WINDOW_S", 3600.0)
    store = _AtomicStore()
    ledger = SpendLedger(store)

    # First idle write fires immediately without waiting for the coalesce window.
    first = ledger.record("u1", 0.1, api_key_id=7)
    assert first is not None
    await asyncio.wait_for(first, timeout=1.0)
    assert len(store.batches) == 1

    # Subsequent burst waits inside the post-write coalesce window and folds into one batch.
    for idx in range(5):
        ledger.record("u1", 0.02, api_key_id=7)
        ledger.record(f"u-{idx}", 0.01)
    from serving.observability.tracked_tasks import pending_tracked_tasks

    await asyncio.sleep(0)
    assert len(store.batches) == 1
    assert pending_tracked_tasks().get("cost_increment", 0) == 0

    # flush() wakes the waiting writer immediately rather than waiting out the window.
    assert await asyncio.wait_for(ledger.flush(timeout=1.0), timeout=1.0)
    assert len(store.batches) == 2
    assert store.totals()[("u1", 7, utc_day())] == (Decimal("0.200000"), 6)


async def test_coalescing_writer_flushes_early_at_batch_request_threshold(monkeypatch):
    monkeypatch.setattr(spend_ledger, "_WRITE_COALESCE_WINDOW_S", 3600.0)
    monkeypatch.setattr(spend_ledger, "_WRITE_BATCH_MAX_REQUESTS", 4)
    store = _AtomicStore()
    ledger = SpendLedger(store)

    first = ledger.record("u1", 0.1)
    assert first is not None
    await asyncio.wait_for(first, timeout=1.0)
    assert len(store.batches) == 1

    for _ in range(4):
        task = ledger.record("u1", 0.05)
    assert task is not None
    await asyncio.wait_for(task, timeout=1.0)
    assert len(store.batches) == 2
    assert store.totals()[("u1", None, utc_day())] == (Decimal("0.300000"), 5)


@pytest.mark.asyncio
async def test_closed_pool_stops_retry_preserves_unwritten_and_reports_unconfirmed(
    caplog, monkeypatch
):
    """A permanently closed asyncpg pool stops retries without hanging and preserves owed spend."""
    import asyncpg

    class _PoolStore:
        atomic_cost_increments = True

        def __init__(self) -> None:
            self.closed = False
            self.calls = 0

        async def increment_user_costs(self, increments) -> None:
            self.calls += 1
            if self.closed:
                raise asyncpg.InterfaceError("pool is closed")

    store = _PoolStore()
    ledger = SpendLedger(store)
    t1 = ledger.record("u-closed", 0.01)
    assert t1 is not None
    await t1
    assert store.calls == 1

    # Second burst sits in 20ms coalesce timer; pool then closes before timer fires.
    ledger.record("u-closed", 0.02)
    assert ledger._coalesce_timer is not None
    assert ledger.unwritten() == (0.02, 1)
    store.closed = True

    # flush() makes the one attempt the pool refuses, then returns False without hanging,
    # cancels timers, and preserves owed spend.
    ok = await asyncio.wait_for(ledger.flush(timeout=1.0), timeout=0.5)
    assert ok is False
    assert store.calls == 2
    assert ledger._coalesce_timer is None
    assert ledger._retry is None
    assert ledger.unwritten() == (0.02, 1)
    report = ledger.handoff_report()
    assert report["owed_usd"] == 0.02
    assert report["owed_requests"] == 1
    assert report["finished"] is False
    assert report["confirmed"] is False

    # When the ledger's first write meets InterfaceError("pool is closed"), the
    # failed batch is restored into pending, retries stop, and handoff reports unconfirmed.
    class _RaceClosedStore:
        atomic_cost_increments = True

        async def increment_user_costs(self, increments) -> None:
            raise asyncpg.InterfaceError("pool is closed")

    race_store = _RaceClosedStore()
    race_ledger = SpendLedger(race_store)
    task = race_ledger.record("u-race", 0.03)
    assert task is not None
    await asyncio.wait_for(task, timeout=0.5)
    assert race_ledger._retry is None
    assert race_ledger.unwritten() == (0.03, 1)
    race_report = race_ledger.handoff_report()
    assert race_report["owed_usd"] == 0.03
    assert race_report["owed_requests"] == 1
    assert race_report["finished"] is False
    assert race_report["confirmed"] is False
    assert await asyncio.wait_for(race_ledger.flush(timeout=1.0), timeout=0.5) is False

    # flush_all() returns promptly without hanging and logs the unwritten shutdown warning.
    import weakref

    from serving import spend_ledger as sl_mod

    monkeypatch.setattr(sl_mod, "_LEDGERS", weakref.WeakKeyDictionary())
    monkeypatch.setattr(sl_mod, "_PINNED", {})

    pin_store = _PoolStore()
    pin_ledger = sl_mod.ledger_for(pin_store)
    t_pin = pin_ledger.record("u-pin", 0.01)
    assert t_pin is not None
    await t_pin
    pin_ledger.record("u-pin", 0.02)
    pin_store.closed = True
    caplog.clear()
    await asyncio.wait_for(sl_mod.flush_all(timeout=1.0), timeout=0.5)
    assert pin_ledger.unwritten() == (0.02, 1)
    assert any(
        "Shutting down with cost not written to the counters" in rec.message
        for rec in caplog.records
    )


async def test_blocked_write_accumulates_backlog_beyond_flush_trigger_and_flushes_on_unblock():
    """20ms and 64-request thresholds trigger flushes; a blocked write still tracks full backlog."""

    class _BlockedStore:
        atomic_cost_increments = True

        def __init__(self) -> None:
            self.block = asyncio.Event()
            self.started = asyncio.Event()
            self.calls = 0

        async def increment_user_costs(self, increments) -> None:
            self.calls += 1
            self.started.set()
            await self.block.wait()

    store = _BlockedStore()
    ledger = SpendLedger(store)
    ledger.record("u-blocked", 0.01)
    await store.started.wait()
    for _ in range(100):
        ledger.record("u-blocked", 0.01)
    await asyncio.sleep(0.050)
    report = ledger.handoff_report()
    assert report["owed_requests"] == 101
    assert report["finished"] is False
    store.block.set()
    assert await asyncio.wait_for(ledger.flush(timeout=1.0), timeout=0.5) is True
    assert ledger.unwritten() == (0, 0)
    assert store.calls == 2


async def test_usd_gate_matches_post_flush_across_sub_microdollar_rounding_and_order():
    """Pre-flush and post-flush USD gates agree on per-call microdollar rounding and order."""
    store = _AtomicStore()
    ledger = SpendLedger(store)

    # Warm one write so subsequent records enter the 20ms coalescing window.
    t0 = ledger.record("u-warm", 0.01, api_key_id=1)
    assert t0 is not None
    await t0

    # 1. Sub-microdollar rounding cases matching real counter writes:
    #    - 1003 tokens @ $0.10/1M = $0.0001003 -> counted $0.000100 -> 0.9899 + 0.000100 + 0.01 <= 1.0 (allowed)
    #    - 336, 336, 326 tokens @ $0.10/1M -> counted 0.000034 + 0.000034 + 0.000033 = 0.000101 -> > 1.0 (refused)
    for idx, (token_counts, expect_allowed) in enumerate(
        [((1003,), True), ((336, 336, 326), False)]
    ):
        uid = f"u-round-{idx}"
        key_id = 100 + idx
        read_at = time.monotonic()
        for n in token_counts:
            ledger.record(uid, (n * 0.10) / 1_000_000, api_key_id=key_id)

        for scope in ("account", "key"):
            pre = _check(
                ledger,
                user_id=uid,
                key_id=key_id,
                read_at=read_at,
                account_quota_usd=1.0 if scope == "account" else 2.0,
                account_spent_usd=0.9899,
                key_budget_daily_usd=1.0 if scope == "key" else None,
                key_spent_today_usd=0.9899 if scope == "key" else 0.0,
            )
            res_pre, ref_pre = pre.admit()
            if res_pre is not None:
                res_pre.release()
            assert (ref_pre is None) is expect_allowed

        assert await ledger.flush()
        landed_total = float(store.totals()[(uid, key_id, utc_day())][0])
        post_read = time.monotonic()
        for scope in ("account", "key"):
            post = _check(
                ledger,
                user_id=uid,
                key_id=key_id,
                read_at=post_read,
                account_quota_usd=1.0 if scope == "account" else 2.0,
                account_spent_usd=0.9899 + landed_total,
                key_budget_daily_usd=1.0 if scope == "key" else None,
                key_spent_today_usd=(0.9899 + landed_total) if scope == "key" else 0.0,
            )
            res_post, ref_post = post.admit()
            if res_post is not None:
                res_post.release()
            assert (ref_post is None) is expect_allowed

    # 2. Order invariance (0.1 + 0.2 + 0.3 == 0.6 exact, never 0.6000000000000001).
    for idx, order in enumerate([(0.1, 0.2, 0.3), (0.3, 0.2, 0.1)]):
        uid = f"u-order-{idx}"
        key_id = 200 + idx
        start = time.monotonic()
        for cost in order:
            ledger.record(uid, cost, api_key_id=key_id)
        for scope in ("account", "key"):
            check = _check(
                ledger,
                user_id=uid,
                key_id=key_id,
                read_at=start,
                account_quota_usd=0.61 if scope == "account" else 2.0,
                account_spent_usd=0.0,
                key_budget_daily_usd=0.61 if scope == "key" else None,
                key_spent_today_usd=0.0,
            )
            recorded = ledger.recorded_costs(check)
            assert type(recorded[0]) is float and recorded[0] == 0.6
            assert check.refusal() is None
            res, ref = check.admit()
            assert ref is None and res is not None
            res.release()
        assert await ledger.flush()
        # Landed entries within the window also sum in exact Decimal.
        check_after = _check(
            ledger,
            user_id=uid,
            key_id=key_id,
            read_at=start,
            account_quota_usd=0.61,
            account_spent_usd=0.0,
        )
        assert ledger.recorded_costs(check_after)[0] == 0.6
        assert check_after.refusal() is None

    # 3. PG counter read (0.1) + unconfirmed (0.2) sums in Decimal so 0.3 + 0.01 <= 0.31.
    ledger.record("u-pg-mem", 0.2, api_key_id=300)
    combo = _check(
        ledger,
        user_id="u-pg-mem",
        key_id=300,
        read_at=time.monotonic(),
        account_quota_usd=0.31,
        account_spent_usd=0.1,
    )
    assert combo.refusal() is None
    assert await ledger.flush()


async def test_flush_zero_timeout_wakes_coalesced_write_without_stranding():
    """``flush(timeout=0)`` during coalescing starts the writer instead of stranding pending costs."""
    store = _AtomicStore()
    ledger = SpendLedger(store)

    t0 = ledger.record("u-warm", 0.01, api_key_id=1)
    assert t0 is not None
    await t0

    ledger.record("u-flush-zero", 0.02, api_key_id=2)
    assert ledger._coalesce_timer is not None
    assert ledger._writer is None

    drained = await ledger.flush(timeout=0)
    assert drained is False
    assert ledger._coalesce_timer is None
    assert ledger._writer is not None

    await asyncio.wait_for(ledger._writer, timeout=0.5)
    assert ledger.unwritten() == (0, 0)
    assert store.totals()[("u-flush-zero", 2, utc_day())] == (Decimal("0.020000"), 1)


async def test_cross_project_and_org_headroom_matches_pre_and_post_flush():
    """Project and organization headroom keep identical float association pre- and post-flush."""
    from serving.utils import context as req_ctx

    async def _run_project_case(*, before: bool) -> tuple[float, float, bool]:
        store = _AtomicStore()
        store.gate = asyncio.Event()
        ledger = SpendLedger(store)
        try:
            spent = 0.01 if before else 0.04
            common = {
                "ledger": ledger,
                "user_id": "u-proj-assoc",
                "key_id": 1,
                "read_at": time.monotonic(),
                "account_quota_usd": 0.09,
                "account_spent_usd": spent,
            }
            if before:
                req_ctx.update({req_ctx.PROJECT_ID: "proj-a"})
                try:
                    ledger.record("u-proj-assoc", 0.03, api_key_id=1)
                finally:
                    req_ctx.reset_request_scope()
            proj_check = SpendCheck(
                **common,
                project_id="proj-a",
                project_budget_daily_usd=0.08,
                project_spent_today_usd=spent,
            )
            first, r1 = proj_check.admit(0.02)
            second, r2 = proj_check.admit(1.0)
            assert first is not None and r1 is None
            assert second is not None and r2 is None
            other_check = SpendCheck(
                **{**common, "key_id": 2},
                project_id="proj-b",
            )
            third, _ = other_check.admit()
            return first.amount, second.amount, third is not None
        finally:
            store.gate.set()
            assert await ledger.flush()

    before_proj = await _run_project_case(before=True)
    after_proj = await _run_project_case(before=False)
    assert before_proj == after_proj == (0.02, 0.02, True)

    async def _run_org_case(*, before: bool) -> tuple[float, float, bool]:
        store = _AtomicStore()
        store.gate = asyncio.Event()
        ledger = SpendLedger(store)
        try:
            spent = 0.01 if before else 0.04
            common = {
                "ledger": ledger,
                "user_id": "u-org-assoc",
                "key_id": 1,
                "read_at": time.monotonic(),
                "account_quota_usd": 0.09,
                "account_spent_usd": spent,
                "organization_id": "org-a",
                "organization_limit_usd": 0.08,
                "organization_spent_month_usd": spent,
            }
            if before:
                ledger.record("u-org-assoc", 0.03, api_key_id=1)
            org_check = SpendCheck(**common)
            first, r1 = org_check.admit(0.02)
            second, r2 = org_check.admit(1.0)
            assert first is not None and r1 is None
            assert second is not None and r2 is None
            # Another account check outside the org sees the exact account reservations (0.04).
            acct_only = SpendCheck(
                ledger=ledger,
                user_id="u-org-assoc",
                key_id=2,
                read_at=common["read_at"],
                account_quota_usd=0.09,
                account_spent_usd=spent,
            )
            third, _ = acct_only.admit()
            return first.amount, second.amount, third is not None
        finally:
            store.gate.set()
            assert await ledger.flush()

    before_org = await _run_org_case(before=True)
    after_org = await _run_org_case(before=False)
    assert before_org == after_org == (0.02, 0.02, True)


async def test_sub_microdollar_recorded_costs_matches_counter_while_billing_preserves_raw():
    """Sub-microdollar charges round to 0 in recorded_costs/counters while billing_fields keeps raw."""
    from serving.servers.usage_billing import billing_fields, spent_now

    store = _AtomicStore()
    ledger = SpendLedger(store)
    t0 = ledger.record("u-warm", 0.01)
    assert t0 is not None
    await t0

    check = _check(
        ledger,
        user_id="u-submicro",
        key_id=7,
        read_at=time.monotonic(),
        account_quota_usd=1.0,
        account_spent_usd=0.0,
    )
    for _ in range(3):
        ledger.record("u-submicro", 0.0000004, api_key_id=7)

    assert ledger.recorded_costs(check)[0] == 0.0
    reported = billing_fields(cost=0.0000004, check=spent_now(check))
    assert reported["cost_usd"] == 0.0000004
    assert reported["quota"]["spent_usd"] == 0.0
    assert await ledger.flush()
    assert store.totals()[("u-submicro", 7, utc_day())] == (Decimal("0.000000"), 3)
