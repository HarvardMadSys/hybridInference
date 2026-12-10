"""Pairing the shadow's outcome with the user's, one row per sample.

A sample is opened when its copy is taken, with everything its row carries but
the two arms, under the shadow's request id: the id the copy point mints, which
the user's request carries in its context (``req_ctx.EXPERIMENT_FORK``) and its
``api_logs`` row in its metadata. A request is sampled by one experiment at
most. The shadow's arm arrives from its task; the user's from the row the
request logs (:meth:`PairRegistry.add_primary`), with that row's request id.
Whichever comes second completes the row, which is then written once. When the
shadow is first, its arm is written at once and the user's arm completes that
row when it comes, since a later write of a sample fills in what an earlier one
left empty.

The copy point also says when the user's request is over
(:meth:`PairRegistry.primary_ended`): with how it ended, when it ended with an
error, or else to wait only a short grace for its row. A row logged after the
response, as a stream closed once the client had gone is, still arrives within
that grace.

The registry is bounded: when it is full, no request is sampled. A sample whose
user's arm never comes is written as it stands once its deadline passes, and
every open sample is written as it stands when the process stops.

An answer's text is never held here unless the sample stores text: each arm
comes with its answer's length and keyed hash already taken.
"""

from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from serving.storage.experiment_store import ArmOutcome, ExperimentResult, ShadowOutcome

#: Samples open at once, at most, in one process.
MAX_PENDING = 4096


@dataclass(slots=True)
class _Pending:
    sample: ExperimentResult
    deadline: float
    primary: ArmOutcome | None = None
    shadow: ShadowOutcome | None = None
    #: Whether the shadow's side is settled: its arm arrived, or none will (a decline).
    shadow_settled: bool = False
    #: Whether a row holding the shadow's side has been written already.
    shadow_written: bool = False


class PairRegistry:
    """The samples whose rows are not complete yet, by the shadow's request id."""

    def __init__(
        self,
        emit: Callable[[ExperimentResult], None],
        *,
        max_pending: int = MAX_PENDING,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Pair arms, handing each row to write to *emit*, which must not block or raise."""
        self._emit = emit
        self._max_pending = max_pending
        self._clock = clock
        self._pending: dict[str, _Pending] = {}

    def __len__(self) -> int:
        return len(self._pending)

    @property
    def full(self) -> bool:
        """Whether no more samples may be opened."""
        return len(self._pending) >= self._max_pending

    def __contains__(self, key: object) -> bool:
        return key in self._pending

    def sample(self, key: str) -> ExperimentResult | None:
        """The open sample of shadow *key*, as it stands, or None."""
        pending = self._pending.get(key)
        return None if pending is None else pending.sample

    def open(self, key: str, sample: ExperimentResult, *, wait_s: float) -> bool:
        """Open a sample whose shadow is running.

        Args:
            key: The shadow's request id.
            sample: The row without its arms.
            wait_s: How long to wait for both arms before writing what is there.

        Returns:
            False when the registry is full or *key* is open already, and
            nothing was opened.
        """
        if self.full or key in self._pending:
            return False
        self._pending[key] = _Pending(sample=sample, deadline=self._clock() + wait_s)
        return True

    def open_declined(self, key: str, sample: ExperimentResult, *, wait_s: float) -> bool:
        """Open a sample no shadow runs for: its row waits only for the user's arm.

        *sample* carries its ``decline_reason``. Returns False when nothing was
        opened, as :meth:`open` does.
        """
        if not self.open(key, sample, wait_s=wait_s):
            return False
        self._pending[key].shadow_settled = True
        return True

    def add_primary(self, key: str, arm: ArmOutcome, *, primary_request_id: str | None) -> bool:
        """Take the user's arm, from the row with *primary_request_id*; False when none is open.

        The first arm is the arm: a request that logs a second row (an
        observation that failed after its row) keeps its first.
        """
        pending = self._pending.get(key)
        if pending is None or pending.primary is not None:
            return False
        pending.primary = arm
        if primary_request_id is not None:
            pending.sample = dataclasses.replace(
                pending.sample, primary_request_id=primary_request_id
            )
        if pending.shadow_written:
            # The shadow's side is in its row already: complete it.
            self._close(key, dataclasses.replace(_slim(pending.sample), primary=arm))
        elif pending.shadow_settled:
            self._close(
                key,
                dataclasses.replace(pending.sample, primary=arm, shadow=pending.shadow),
            )
        return True

    def primary_ended(self, key: str, *, grace_s: float, arm: ArmOutcome | None = None) -> None:
        """The user's request is over: take *arm* as its arm, or wait *grace_s* for its row.

        Args:
            key: The shadow's request id.
            grace_s: How long a row logged after the response may still take.
            arm: How the request ended, when it ended with an error that may
                have logged no row; taken only when no row came first.
        """
        pending = self._pending.get(key)
        if pending is None or pending.primary is not None:
            return
        if arm is not None:
            self.add_primary(key, arm, primary_request_id=None)
            return
        pending.deadline = min(pending.deadline, self._clock() + grace_s)

    def add_shadow(
        self,
        key: str,
        arm: ShadowOutcome,
        *,
        sample: ExperimentResult,
        prompt_text: str | None = None,
    ) -> None:
        """Take the shadow's arm, writing its row now or with the user's arm.

        Args:
            key: The shadow's request id.
            arm: How the shadow ended.
            sample: The sample as it was opened, written as it stands if the
                registry no longer holds it.
            prompt_text: The prompt, for a sample that keeps text.
        """
        pending = self._pending.get(key)
        if pending is None:
            row = dataclasses.replace(sample, shadow=arm)
            if prompt_text is not None:
                row = dataclasses.replace(row, prompt_text=prompt_text)
            self._emit(row)
            return
        if prompt_text is not None:
            pending.sample = dataclasses.replace(pending.sample, prompt_text=prompt_text)
        pending.shadow = arm
        pending.shadow_settled = True
        if pending.primary is not None:
            self._close(
                key,
                dataclasses.replace(pending.sample, primary=pending.primary, shadow=arm),
            )
            return
        # The user's request is still running: write the shadow's side now, so
        # the row exists however long that takes, and keep what completes it.
        self._emit(dataclasses.replace(pending.sample, shadow=arm))
        pending.shadow_written = True
        pending.sample = _slim(pending.sample)

    def sweep(self) -> int:
        """Write the samples whose deadline passed as they stand; return how many."""
        now = self._clock()
        overdue = [key for key, p in self._pending.items() if p.deadline <= now]
        for key in overdue:
            self._write_as_it_stands(key)
        return len(overdue)

    def flush(self) -> int:
        """Write every open sample as it stands; return how many."""
        keys = list(self._pending)
        for key in keys:
            self._write_as_it_stands(key)
        return len(keys)

    def _write_as_it_stands(self, key: str) -> None:
        pending = self._pending.pop(key, None)
        if pending is None:
            return
        if pending.shadow_written:
            # Its row holds the shadow's side, and the user's arm never came.
            return
        self._emit(
            dataclasses.replace(pending.sample, primary=pending.primary, shadow=pending.shadow)
        )

    def _close(self, key: str, row: ExperimentResult) -> None:
        self._pending.pop(key, None)
        self._emit(row)


def _slim(sample: ExperimentResult) -> ExperimentResult:
    """*sample* without what its first write already stored: the prompt's text."""
    if sample.prompt_text is None:
        return sample
    return dataclasses.replace(sample, prompt_text=None)
