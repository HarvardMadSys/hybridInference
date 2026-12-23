"""/user/usage reports the account's usage whether or not it has an active key."""

from unittest.mock import AsyncMock

import pytest

from serving.servers.routers import user_routes
from serving.storage.pools import DatabaseBusyError

pytestmark = pytest.mark.asyncio

_FIGURES = {
    "requests": 5,
    "prompt_tokens": 1113,
    "completion_tokens": 842,
    "cache_read_tokens": 64,
    "cache_write_tokens": 32,
    "reasoning_tokens": 210,
    "reasoning_tokens_known_requests": 4,
    "cost_usd": 0.0062,
}


@pytest.fixture(autouse=True)
def _role_cap(monkeypatch):
    async def _cap(role, rt, *, is_admin=False):
        return 1

    monkeypatch.setattr(user_routes, "get_user_concurrency_for_role", _cap)
    monkeypatch.setattr(user_routes, "get_runtime_settings_instance", lambda: None)


async def _usage(key_row, log_store, period="today"):
    op_store = AsyncMock()
    op_store.get_active_key_by_account.return_value = key_row
    op_store.get_user_cost_today.return_value = 0.0062
    return await user_routes.get_usage(
        period=period,
        current_user={"user_id": "u1", "role": "free"},
        op_store=op_store,
        log_store=log_store,
    )


@pytest.mark.parametrize(
    ("period", "window"),
    [("today", "today"), ("week", "week"), ("month", "month"), ("all", "alltime")],
)
async def test_the_usage_is_the_one_an_unused_new_key_shows(period, window):
    log_store = AsyncMock()
    log_store.get_user_usage_detail.return_value = {
        "month": {**_FIGURES, "requests": 9},
        window: _FIGURES,
    }

    without_key = await _usage(None, log_store, period)
    with_key = await _usage({"quota_daily_cost_usd": 5.0}, log_store, period)

    assert without_key.usage == with_key.usage
    assert without_key.usage.model_dump(include=set(_FIGURES)) == _FIGURES


async def test_the_quota_stays_empty_without_a_key():
    log_store = AsyncMock()
    log_store.get_user_usage_detail.return_value = {"today": _FIGURES, "month": _FIGURES}

    quota = (await _usage(None, log_store)).quota

    assert quota.has_key is False
    assert quota.daily_limit_usd is None
    assert quota.monthly_limit_usd is None
    assert quota.spent_today_usd is None
    assert quota.spent_month_usd is None
    assert quota.remaining_today_usd is None


async def test_a_busy_database_is_not_reported_as_no_usage():
    log_store = AsyncMock()
    log_store.get_user_usage_detail.side_effect = DatabaseBusyError("busy")

    with pytest.raises(DatabaseBusyError):
        await _usage(None, log_store)
