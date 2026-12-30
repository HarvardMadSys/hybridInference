"""Costs written to the operational store's counters: adding one, and reading a mock's."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from serving.accounting import get_accounting_policy
from serving.spend_ledger import utc_day
from serving.storage.base import CostIncrement

if TYPE_CHECKING:
    from decimal import Decimal


async def add_cost(
    store: Any,
    user_id: str,
    cost_usd: Any,
    *,
    day: str | None = None,
    api_key_id: int | None = None,
    requests: int = 1,
    project_id: str | None = None,
) -> None:
    """Add one cost in USD to the counters of *store*, today's unless *day* is given."""
    await store.increment_user_costs(
        [CostIncrement(user_id, day or utc_day(), api_key_id, cost_usd, requests, project_id)]
    )


async def add_native_cost(
    store: Any,
    user_id: str,
    amount: Decimal,
    *,
    api_key_id: int | None = None,
    project_id: str | None = None,
) -> None:
    """Add one cost in the ledger currency to today's counters of *store*."""
    cost_usd = get_accounting_policy().to_usd(amount)
    await store.increment_user_costs(
        [CostIncrement(user_id, utc_day(), api_key_id, cost_usd, 1, project_id, amount)]
    )


def written_costs(store: Any) -> list[CostIncrement]:
    """Every increment *store*, whose ``increment_user_costs`` is an ``AsyncMock``, was given.

    ``cost_usd`` is a float, to compare with ``pytest.approx``.
    """
    return [
        increment._replace(cost_usd=float(increment.cost_usd))
        for call in store.increment_user_costs.await_args_list
        for increment in call.args[0]
    ]
