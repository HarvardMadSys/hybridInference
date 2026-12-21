"""The spend ledger on a non-USD ledger: native charges, native limits, exact writes.

The ledger counts in the deployment's accounting currency
(``docs/operator/accounting.md``): a CNY deployment records the native charge
its prices produce, reserves native estimates, compares native limits as exact
decimals and writes the native counters. A USD deployment keeps exactly the
upstream behaviour, which ``test_spend_ledger.py`` covers.
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from serving import accounting, quota
from serving.accounting import AccountingPolicy
from serving.spend_ledger import SpendCheck, SpendLedger, utc_day

if TYPE_CHECKING:
    from serving.storage.base import CostIncrement

pytestmark = pytest.mark.asyncio

RATE = Decimal("6.7180")


@pytest.fixture
def cny(monkeypatch: pytest.MonkeyPatch) -> AccountingPolicy:
    policy = AccountingPolicy(
        currency="CNY",
        usd_to_currency_rate=RATE,
        rate_date="2026-11-05",
        rate_source="https://example.test/synthetic-fixed-rate",
    )
    monkeypatch.setattr(accounting, "_policy", policy)
    return policy


class _AtomicStore:
    atomic_cost_increments = True

    def __init__(self) -> None:
        self.batches: list[list[CostIncrement]] = []

    async def increment_user_costs(self, increments: list[CostIncrement]) -> None:
        self.batches.append(list(increments))


def _check(ledger: SpendLedger | None, **overrides: Any) -> SpendCheck:
    fields: dict[str, Any] = {
        "ledger": ledger,
        "user_id": "u1",
        "key_id": None,
        "read_at": time.monotonic(),
        "account_quota_usd": Decimal("67.18"),
        "account_spent_usd": Decimal(0),
    }
    fields.update(overrides)
    return SpendCheck(**fields)


async def test_a_native_charge_is_written_to_the_native_counters_exactly(cny):
    store = _AtomicStore()
    ledger = SpendLedger(store)
    ledger.record("u1", 0.0725, api_key_id=42)
    assert await ledger.flush()

    (increment,) = store.batches[0]
    assert increment.cost_amount == Decimal("0.072500000000")
    # The USD value is the equivalent of exactly that native amount.
    assert increment.cost_usd == Decimal("0.072500000000") / RATE
    assert (increment.user_id, increment.api_key_id, increment.day) == ("u1", 42, utc_day())


async def test_a_native_daily_quota_refuses_on_its_exact_amount(cny):
    ledger = SpendLedger(_AtomicStore())
    # 67.18 CNY limit, 67.11 spent: the 0.06718 CNY estimate still fits.
    assert _check(ledger, account_spent_usd=Decimal("67.11")).refusal() is None
    refusal = _check(ledger, account_spent_usd=Decimal("67.12")).refusal()
    assert refusal is not None
    assert (refusal.scope, refusal.window) == ("account", "day")
    assert refusal.limit_amount == Decimal("67.18")
    assert refusal.spent_amount == Decimal("67.12")
    # The USD fields keep their USD meaning.
    assert refusal.limit_usd == pytest.approx(10.0)


async def test_a_reservation_never_falls_below_the_native_minimum(cny):
    # A caller passing the USD-sized flat estimate still reserves the native one.
    ledger = SpendLedger(_AtomicStore())
    reservation, refusal = _check(ledger).admit(quota.ESTIMATED_REQUEST_COST_USD)
    assert refusal is None
    assert reservation is not None
    assert reservation.amount == quota.estimated_request_cost()


class _FailingOnceStore(_AtomicStore):
    """The PostgreSQL store's shape, whose first write fails with the database down."""

    def __init__(self) -> None:
        super().__init__()
        self.failures = 1

    async def increment_user_costs(self, increments: list[CostIncrement]) -> None:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("db down")
        await super().increment_user_costs(increments)


async def test_a_failed_native_write_is_retried_with_its_exact_amount(cny):
    """A transient failure requeues the native charge; the retry writes it whole, once."""
    store = _FailingOnceStore()
    ledger = SpendLedger(store)
    task = ledger.record("u1", Decimal("0.000000050583"), api_key_id=7)
    await asyncio.wait({task})
    assert store.batches == []
    # Still counted while it waits for the retry.
    assert ledger.unwritten() == (Decimal("0.000000050583"), 1)
    assert await ledger.flush()
    (increment,) = store.batches[0]
    assert increment.cost_amount == Decimal("0.000000050583")
    assert increment.requests == 1
    assert ledger.unwritten() == (0, 0)
