"""Admin Recent Requests for one account: ``account_id``, an exact match.

Admin → Users lists an account's requests with it. The substring search
(``user_id``) matches ids, names and emails, so no index can serve it, and for
an account with few recent requests it read every account's rows of the week
until the general pool's minute ran out. These pin the exact filter: the
account's id compared as is, and a count that needs no join. With nothing but a
time range beside it, the page is read newest first under the settings that
keep it to the account's own rows (:mod:`serving.storage.account_rows`), with a
statement timeout past which the list answers as busy. Any other filter keeps
the planner's choice. The PostgreSQL test of the same name runs it.
"""

from __future__ import annotations

import asyncpg
import pytest

from serving.servers.routers.admin import metrics
from serving.storage import account_rows
from serving.storage.pools import DatabaseBusyError
from tests.fixtures.admin_requests import _app, _client, _Pool, _row


@pytest.fixture(autouse=True)
def _isolate_count_cache():
    metrics._RECENT_REQUESTS_COUNT_CACHE.clear()
    yield
    metrics._RECENT_REQUESTS_COUNT_CACHE.clear()


async def _list(pool: _Pool, query: str) -> dict:
    async with _client(_app(pool)) as http:
        resp = await http.get(f"/admin/recent-requests?{query}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _pinned(pool: _Pool) -> bool:
    """Whether a read ran under the settings of an account's own rows."""
    return any(
        account_rows.NEWEST_FIRST_READ_SETTINGS in call.args[0]
        for call in pool.conn.execute.await_args_list
    )


@pytest.mark.asyncio
async def test_an_account_is_matched_exactly_and_read_through_its_own_rows():
    pool = _Pool([_row()])

    body = await _list(pool, "account_id=user-1")

    assert [r["request_id"] for r in body["requests"]] == ["req-1"]
    (page_sql, page_args), (count_sql, count_args) = pool.fetches[0], pool.counts[0]
    assert "l.user_id = $" in page_sql
    assert "ILIKE" not in page_sql
    assert "user-1" in page_args
    assert "ORDER BY l.timestamp DESC, l.cost_usd DESC" in page_sql
    pool.conn.execute.assert_any_await(metrics._ACCOUNT_PAGE_READ_SETTINGS)
    assert "SET LOCAL statement_timeout" in metrics._ACCOUNT_PAGE_READ_SETTINGS
    assert account_rows.NEWEST_FIRST_READ_SETTINGS in metrics._ACCOUNT_PAGE_READ_SETTINGS
    # The count needs no users row: an index-only range of the account's rows.
    assert "JOIN users" not in count_sql
    assert "user-1" in count_args


@pytest.mark.asyncio
async def test_a_time_range_beside_the_account_still_reads_its_own_rows():
    """A range of the same index: the page still stops after one page of rows."""
    pool = _Pool([_row()])

    await _list(
        pool,
        "account_id=user-1&days=30&outcome=all&source=all"
        "&start_time=2026-12-01T00:00:00Z&end_time=2026-12-02T00:00:00Z",
    )

    assert "ORDER BY l.timestamp DESC, l.cost_usd DESC" in pool.fetches[0][0]
    assert _pinned(pool)


@pytest.mark.asyncio
async def test_the_search_keeps_its_substring_match_and_plan():
    pool = _Pool([_row()])

    await _list(pool, "user_id=user-1")

    page_sql = pool.fetches[0][0]
    assert "l.user_id ILIKE" in page_sql
    assert "l.user_id = $" not in page_sql
    assert "ORDER BY l.timestamp DESC" in page_sql
    assert "l.cost_usd DESC" not in page_sql
    assert not _pinned(pool)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "narrower",
    [
        "session_id=s-1",
        "batch_id=batch_a",
        "model_id=glm",
        "outcome=errors",
        "status_code=500",
        "request_type=chat",
        "source=interactive",
        "user_id=ada",
    ],
)
async def test_any_other_filter_keeps_the_planners_choice(narrower):
    """Forced newest first, a filter few of a busy account's rows match would read
    all of its rows of the lookback to find them; a session or a batch has a
    narrower index of its own."""
    pool = _Pool([_row()])

    await _list(pool, f"account_id=user-1&{narrower}")

    page_sql = pool.fetches[0][0]
    assert "l.user_id = $" in page_sql
    assert "ORDER BY l.timestamp DESC" in page_sql
    assert "l.cost_usd DESC" not in page_sql
    assert not _pinned(pool)


@pytest.mark.asyncio
async def test_a_page_past_its_statement_timeout_answers_busy():
    """A 503 with ``Retry-After`` from the app's handler, not the pool's minute."""
    pool = _Pool([_row()])
    pool.conn.fetch.side_effect = asyncpg.QueryCanceledError(
        "canceling statement due to statement timeout"
    )

    async with _client(_app(pool)) as http:
        with pytest.raises(DatabaseBusyError):
            await http.get("/admin/recent-requests?account_id=user-1")
