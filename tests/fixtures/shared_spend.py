"""An in-memory stand-in for :class:`serving.shared_spend.store.SharedSpendStore`.

For unit and API tests of the shared ledger's own logic and of its call sites.
It keeps the protocol's outcomes (admitted / refused, settled / released /
missing) but none of its concurrency: what the real statements
guarantee is tested against PostgreSQL in
``tests/integration/serving/storage/test_shared_spend_postgres.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
from decimal import Decimal
from typing import Any

from serving.shared_spend.store import AdmissionOutcome, SettlementResult, SpendSnapshot


class FakePool:
    """A pool whose connections are nothing: the fake backend ignores them."""

    @contextlib.asynccontextmanager
    async def acquire(self, *, timeout: float | None = None):
        yield None


class FakeSharedBackend:
    """Reservations and counters in dicts; failures and holds injectable."""

    def __init__(self) -> None:
        self.pool = FakePool()
        self.request_pool = FakePool()
        self.fence_secret = None
        self.rows: dict[str, tuple[Any, Decimal]] = {}
        self.counters: dict[str, Decimal] = {}
        self.batches: list[Any] = []
        self.fail_admit: BaseException | None = None
        self.fail_settle: BaseException | None = None
        self.fail_quarantine: BaseException | None = None
        self.quarantine_answer = "quarantined"
        self.quarantine_calls = 0
        # Reservations whose mark always fails (all of them when this is empty
        # and ``fail_quarantine`` is set), and those that were marked, in order.
        self.unmarkable: set[str] = set()
        self.quarantined: list[str] = []
        self.settle_gate: asyncio.Event | None = None
        self.settling = asyncio.Event()
        self._xid = 1000
        # Closures recorded (instance id -> by whom), each purge asked for
        # (instance id, the batch ids it kept), the answers the next purges
        # give, and the rows the survey reads.
        self.closures: dict[str, str] = {}
        self.fail_close: BaseException | None = None
        self.purges: list[tuple[str, list[str]]] = []
        self.purge_answers: list[tuple[int, int]] = []
        self.open_rows: list[dict[str, Any]] = []
        self.fail_summary: BaseException | None = None
        self.summaries: list[bool] = []
        # Raised by the next admissions, one each, before anything is done.
        self.fail_admits: list[BaseException] = []

    def held(self, user_id: str) -> Decimal:
        return sum((a for r, a in self.rows.values() if r.user_id == user_id), Decimal(0))

    async def admit_on(self, conn, request, decide, *, budget_ms, on_xid, pause=None):
        if self.fail_admits:
            raise self.fail_admits.pop(0)
        if self.fail_admit is not None:
            raise self.fail_admit
        self._xid += 1
        on_xid(self._xid)
        if pause is not None:
            await pause("locked")
        zero = Decimal(0)
        existing_entry = self.rows.get(request.reservation_id)
        if getattr(request, "replacing_digest", None) is not None:
            if existing_entry is None:
                return AdmissionOutcome("conflict")
            prior_req, prior_amount = existing_entry
            if prior_req.digest() == request.digest():
                return AdmissionOutcome("existing", reserved_amount=prior_amount)
            if prior_req.digest() != request.replacing_digest:
                return AdmissionOutcome("conflict")
            held = max(zero, self.held(request.user_id) - prior_amount)
        else:
            if existing_entry is not None:
                prior_req, prior_amount = existing_entry
                if prior_req.digest() != request.digest():
                    return AdmissionOutcome("conflict")
                return AdmissionOutcome("existing", reserved_amount=prior_amount)
            held = self.held(request.user_id)
        snapshot = SpendSnapshot(
            account_day=self.counters.get(request.user_id, zero),
            account_month=self.counters.get(request.user_id, zero),
            key_day=zero,
            key_month=zero,
            project_day=zero,
            project_month=zero,
            reserved_account_day=held,
            reserved_account_month=held,
            reserved_key_day=zero,
            reserved_key_month=zero,
            reserved_project_day=zero,
            reserved_project_month=zero,
        )
        if pause is not None:
            await pause("read")
        amount = decide(snapshot)
        if amount is None:
            return AdmissionOutcome("refused", snapshot=snapshot)
        self.rows[request.reservation_id] = (request, amount)
        if pause is not None:
            await pause("inserted")
        outcome = AdmissionOutcome("admitted", reserved_amount=amount, snapshot=snapshot)
        if pause is not None:
            await pause("committed")
        return outcome

    async def transaction_status(self, xids):
        return dict.fromkeys(xids, "aborted")

    async def settle(self, batch, *, pause=None):
        self.settling.set()
        if self.settle_gate is not None:
            await self.settle_gate.wait()
        if self.fail_settle is not None:
            raise self.fail_settle
        result = SettlementResult(batch.batch_id, "applied")
        costs = list(batch.increments)
        for member in batch.members:
            if self.rows.pop(member.reservation_id, None) is None:
                result.add("missing", member.reservation_id)
                continue
            result.add("settled" if member.costs else "released", member.reservation_id)
            costs.extend(member.costs)
        for line in costs:
            self.counters[line.user_id] = self.counters.get(line.user_id, Decimal(0)) + (
                line.cost_amount
            )
        self.batches.append(batch)
        return result

    async def quarantine(self, member, instance_id, *, day, note):
        self.quarantine_calls += 1
        if member.reservation_id in self.unmarkable or (
            self.fail_quarantine is not None and not self.unmarkable
        ):
            raise self.fail_quarantine or ConnectionRefusedError("the mark failed")
        self.quarantined.append(member.reservation_id)
        return self.quarantine_answer

    # -- closure, receipt retention and the survey: what was asked, and canned answers --

    async def close_instance(self, instance_id, *, closed_by, operator=None, reason=None):
        if self.fail_close is not None:
            raise self.fail_close
        new = instance_id not in self.closures
        self.closures.setdefault(instance_id, closed_by)
        return new

    async def purge_receipts(self, instance_id, unanswered, **kwargs):
        self.purges.append((instance_id, sorted(unanswered)))
        return self.purge_answers.pop(0) if self.purge_answers else (0, 0)

    async def purge_closures(self, **kwargs):
        return 0

    async def summary(self, *, exact=True):
        self.summaries.append(exact)
        if self.fail_summary is not None:
            raise self.fail_summary
        return {"reservations": list(self.open_rows), "receipts": {"batches": 0, "members": 0}}
