"""Pairing the copy's outcome with the user's, one row per sample.

A sample is opened when its request is forked, with everything its row
carries but the two arms, under the user's request id: a request is sampled
by one test at most. The copy's arm arrives from its task; the user's from
the row its request logs (:meth:`PairRegistry.add_primary`). Whichever comes
second completes the row, which is then written once. A copy usually
outlasts its user's request; when the copy is first, its arm is written at
once and the user's arm completes that row when it comes, since a later write
of a sample fills in what an earlier one left empty.

The registry is bounded: when it is full, no request is sampled. A sample whose
user's arm never comes (its request logged nothing, or the process missed it)
is written as it stands once its deadline passes, and every open sample is
written as it stands when the process stops.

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

    from serving.storage.traffic_mirror_store import ArmOutcome, MirrorOutcome, MirrorSample

#: Samples open at once, at most, in one process.
MAX_PENDING = 4096


@dataclass(slots=True)
class _Pending:
    sample: MirrorSample
    deadline: float
    primary: ArmOutcome | None = None
    mirror: MirrorOutcome | None = None
    #: Whether the copy's side is settled: its arm arrived, or none will (a decline).
    mirror_settled: bool = False
    #: Whether a row holding the copy's side has been written already.
    mirror_written: bool = False


class PairRegistry:
    """The samples whose rows are not complete yet, by the user's request id."""

    def __init__(
        self,
        emit: Callable[[MirrorSample], None],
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

    def sample(self, key: str) -> MirrorSample | None:
        """The open sample of the user's request *key*, as it stands, or None."""
        pending = self._pending.get(key)
        return None if pending is None else pending.sample

    def open(self, key: str, sample: MirrorSample, *, wait_s: float) -> bool:
        """Open a sample whose copy is running.

        Args:
            key: The user's request id, which its logged row carries.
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

    def open_declined(self, key: str, sample: MirrorSample, *, wait_s: float) -> bool:
        """Open a sample no copy was sent for: its row waits only for the user's arm.

        *sample* carries its ``decline_reason``. Returns False when nothing was
        opened, as :meth:`open` does.
        """
        if not self.open(key, sample, wait_s=wait_s):
            return False
        self._pending[key].mirror_settled = True
        return True

    def add_primary(self, key: str, arm: ArmOutcome) -> bool:
        """Take the user's arm; False when no open sample is named *key*.

        The first arm a request logs is its arm: a request logs one row.
        """
        pending = self._pending.get(key)
        if pending is None or pending.primary is not None:
            return False
        pending.primary = arm
        if pending.mirror_written:
            # The copy's side is in its row already: complete it.
            self._close(key, dataclasses.replace(_slim(pending.sample), primary=arm))
        elif pending.mirror_settled:
            self._close(
                key,
                dataclasses.replace(pending.sample, primary=arm, mirror=pending.mirror),
            )
        return True

    def add_mirror(self, key: str, arm: MirrorOutcome, *, sample: MirrorSample) -> None:
        """Take the copy's arm, writing its row now or with the user's arm.

        Args:
            key: The user's request id.
            arm: How the copy ended.
            sample: The sample as it was opened, written as it stands if the
                registry no longer holds it.
        """
        pending = self._pending.get(key)
        if pending is None:
            self._emit(dataclasses.replace(sample, mirror=arm))
            return
        pending.mirror = arm
        pending.mirror_settled = True
        if pending.primary is not None:
            self._close(
                key,
                dataclasses.replace(pending.sample, primary=pending.primary, mirror=arm),
            )
            return
        # The user's request is still running: write the copy's side now, so the
        # row exists however long that takes, and keep what completes it.
        self._emit(dataclasses.replace(pending.sample, mirror=arm))
        pending.mirror_written = True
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
        if pending.mirror_written:
            # Its row holds the copy's side, and the user's arm never came.
            return
        self._emit(
            dataclasses.replace(pending.sample, primary=pending.primary, mirror=pending.mirror)
        )

    def _close(self, key: str, row: MirrorSample) -> None:
        self._pending.pop(key, None)
        self._emit(row)


def _slim(sample: MirrorSample) -> MirrorSample:
    """*sample* without what its first write already stored: the prompt's text."""
    if sample.prompt_text is None:
        return sample
    return dataclasses.replace(sample, prompt_text=None)
