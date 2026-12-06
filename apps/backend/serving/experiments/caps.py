"""The safety rails that drop a shadow rather than queue it.

Three counters, all of this process:

- :class:`InFlight` counts shadows running now: overall, per experiment and
  per target. A full cap declines a sample; it never waits.
- :class:`TargetBackoff` keeps shadows away from a target that keeps failing,
  answering 429 or having no capacity: 30 seconds, doubling to 15 minutes. A
  route a shadow runs on has no circuit of its own (no router chose it), so
  this is what spares a dead target.
- :class:`DailyUsage` counts each experiment's shadows and their would-be cost
  since the start of the UTC day: the total the results table held at the
  last read, plus this process's shadows that read did not include.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from serving.config.experiments import Experiment
    from serving.storage.experiment_store import DailySpend

#: The first wait after a failure, in seconds.
BACKOFF_BASE_SECONDS = 30.0
#: The longest wait, in seconds.
BACKOFF_MAX_SECONDS = 900.0


class InFlight:
    """The shadows running in this process, overall, per experiment and per target."""

    def __init__(self) -> None:
        self._total = 0
        self._by_experiment: Counter[str] = Counter()
        self._by_target: Counter[str] = Counter()

    @property
    def total(self) -> int:
        """How many shadows are running."""
        return self._total

    def for_experiment(self, experiment_id: str) -> int:
        """How many shadows of *experiment_id* are running."""
        return self._by_experiment[experiment_id]

    def try_acquire(
        self,
        experiment_id: str,
        target: str,
        *,
        total_limit: int,
        experiment_limit: int,
        target_limit: int | None,
    ) -> str | None:
        """Count one more shadow, or say which cap is full.

        Args:
            experiment_id: The experiment the shadow belongs to.
            target: A key naming the target, such as its endpoint id.
            total_limit: The cap on every shadow of this process.
            experiment_limit: The experiment's own cap.
            target_limit: The cap on shadows sent to *target*, or None for none.

        Returns:
            None when the shadow was counted, otherwise the decline reason:
            ``global_cap``, ``experiment_cap`` or ``target_cap``.
        """
        if self._total >= total_limit:
            return "global_cap"
        if self._by_experiment[experiment_id] >= experiment_limit:
            return "experiment_cap"
        if target_limit is not None and self._by_target[target] >= target_limit:
            return "target_cap"
        self._total += 1
        self._by_experiment[experiment_id] += 1
        self._by_target[target] += 1
        return None

    def release(self, experiment_id: str, target: str) -> None:
        """Count one shadow fewer."""
        self._total = max(0, self._total - 1)
        for counter, key in ((self._by_experiment, experiment_id), (self._by_target, target)):
            counter[key] -= 1
            if counter[key] <= 0:
                del counter[key]


@dataclass(slots=True)
class _Backoff:
    failures: int
    until: float


class TargetBackoff:
    """Which targets shadows stay away from, and until when."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._targets: dict[str, _Backoff] = {}

    def remaining(self, target: str) -> float:
        """Seconds until shadows may go to *target* again; 0 when they may now."""
        state = self._targets.get(target)
        if state is None:
            return 0.0
        return max(0.0, state.until - self._clock())

    def record(self, target: str, *, failed: bool) -> None:
        """Note how a shadow sent to *target* ended: a failure doubles the wait, a success clears it."""
        if not failed:
            self._targets.pop(target, None)
            return
        state = self._targets.get(target)
        failures = 1 if state is None else state.failures + 1
        wait = min(BACKOFF_BASE_SECONDS * 2 ** min(failures - 1, 16), BACKOFF_MAX_SECONDS)
        self._targets[target] = _Backoff(failures=failures, until=self._clock() + wait)

    def backing_off(self) -> dict[str, float]:
        """Each target shadows stay away from, with the seconds left."""
        now = self._clock()
        return {
            target: round(state.until - now, 3)
            for target, state in self._targets.items()
            if state.until > now
        }


@dataclass(slots=True)
class _Tally:
    """Shadows and their would-be cost."""

    cost_usd: Decimal = Decimal(0)
    copies: int = 0


@dataclass(frozen=True, slots=True)
class UsageMark:
    """Where a read of the results table's totals began (:meth:`DailyUsage.mark`)."""

    #: When the read began: the day its totals are for.
    at: datetime
    #: Each experiment's rows this process had written by then: shadows, cost.
    written: Mapping[str, tuple[int, Decimal]]


def _utc_day(moment: datetime) -> date:
    return moment.astimezone(UTC).date() if moment.tzinfo is not None else moment.date()


class DailyUsage:
    """Each experiment's shadows since the start of the UTC day, across processes, roughly.

    An experiment's count is what the results table held at the last read of
    it (:meth:`set_totals`: every minute while it runs, and once it starts
    running), plus this process's shadows that read did not include. An
    experiment that stops keeps its last read. A shadow counts from the moment
    it starts (:meth:`add_copy`; its cost once it ends, :meth:`add_cost`) until
    its row is written (:meth:`add_written`) and a read that began after that
    has it: which can be long after the shadow ends, as its row waits for the
    user's arm, then for the writer. A shadow whose row is never written
    (dropped by the writer, or refused by the store) counts until the day
    ends: it ran all the same.

    A shadow counts toward the UTC day its row is dated, as the table's totals
    do. The caps lag other processes by up to a minute.
    """

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or (lambda: datetime.now(UTC))
        self._day: date = _utc_day(self._clock())
        self._stored: dict[str, _Tally] = {}
        #: This process's shadows today, and of those the ones whose rows are written.
        self._started: dict[str, _Tally] = {}
        self._written: dict[str, _Tally] = {}
        #: ``_written`` as it stood when the last read of the table began.
        self._read_written: dict[str, _Tally] = {}

    def _roll(self, now: datetime | None = None) -> date:
        today = _utc_day(now or self._clock())
        if today != self._day:
            self._day = today
            self._stored = {}
            self._started = {}
            self._written = {}
            self._read_written = {}
        return today

    def _tally(
        self, tallies: dict[str, _Tally], experiment_id: str, day: date | None
    ) -> _Tally | None:
        """*experiment_id*'s tally in *tallies*, or None for a shadow dated another day."""
        today = self._roll()
        if day is not None and day != today:
            return None
        return tallies.setdefault(experiment_id, _Tally())

    def mark(self) -> UsageMark:
        """Mark where a read of the table's totals begins; give the mark to :meth:`set_totals`.

        Taken before the read: a row written while the read runs then counts
        twice until the next read, never not at all.
        """
        now = self._clock()
        self._roll(now)
        return UsageMark(
            at=now,
            written={
                experiment_id: (t.copies, t.cost_usd) for experiment_id, t in self._written.items()
            },
        )

    def set_totals(
        self, totals: Mapping[str, DailySpend], mark: UsageMark, *, experiments: Iterable[str]
    ) -> None:
        """Take the results table's totals for *experiments*, read since *mark*.

        An experiment of *experiments* missing from *totals* has no rows today.
        Every other experiment keeps what an earlier read found, so an
        experiment's total and this process's rows that total holds always come
        from the same read. Totals read on a day that has since ended are
        ignored.
        """
        if self._roll() != _utc_day(mark.at):
            return
        for experiment_id in experiments:
            spend = totals.get(experiment_id)
            self._stored[experiment_id] = (
                _Tally()
                if spend is None
                else _Tally(cost_usd=Decimal(spend.cost_usd), copies=int(spend.copied))
            )
            copies, cost = mark.written.get(experiment_id, (0, Decimal(0)))
            self._read_written[experiment_id] = _Tally(cost_usd=cost, copies=copies)

    def add_copy(self, experiment_id: str, *, day: date | None = None) -> None:
        """Count one shadow this process started, its row dated *day* (None: today)."""
        tally = self._tally(self._started, experiment_id, day)
        if tally is not None:
            tally.copies += 1

    def add_cost(
        self, experiment_id: str, cost_usd: Decimal | float | None, *, day: date | None = None
    ) -> None:
        """Add the would-be cost of one of this process's shadows, once it ends."""
        if not cost_usd:
            return
        tally = self._tally(self._started, experiment_id, day)
        if tally is not None:
            tally.cost_usd += Decimal(str(cost_usd))

    def add_written(
        self, experiment_id: str, cost_usd: Decimal | float | None, *, day: date | None = None
    ) -> None:
        """Count one of this process's shadows whose row is now written, with its cost."""
        tally = self._tally(self._written, experiment_id, day)
        if tally is None:
            return
        tally.copies += 1
        if cost_usd:
            tally.cost_usd += Decimal(str(cost_usd))

    def spent(self, experiment_id: str) -> tuple[Decimal, int]:
        """The cost and number of *experiment_id*'s shadows today, as far as this process knows."""
        self._roll()
        stored = self._stored.get(experiment_id) or _Tally()
        started = self._started.get(experiment_id) or _Tally()
        read = self._read_written.get(experiment_id) or _Tally()
        # Never below the table's totals: a row is written only after its shadow starts.
        cost = stored.cost_usd + max(Decimal(0), started.cost_usd - read.cost_usd)
        copies = stored.copies + max(0, started.copies - read.copies)
        return cost, copies

    def exhausted(self, experiment: Experiment) -> str | None:
        """Which daily cap *experiment* has reached: ``daily_budget``, ``daily_requests``, or None."""
        cost, copies = self.spent(experiment.experiment_id)
        budget = experiment.caps.daily_budget_usd
        if budget is not None and cost >= Decimal(str(budget)):
            return "daily_budget"
        limit = experiment.caps.daily_requests
        if limit is not None and copies >= limit:
            return "daily_requests"
        return None
