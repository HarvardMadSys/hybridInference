"""Admin Recent Requests for one account: ``account_id``, an exact match.

Admin → Users lists an account's requests with it. The substring search
(``user_id``) matches ids, names and emails, so no index can serve it, and for
an account with few recent requests it read every account's rows of the week
until the general pool's minute ran out. These pin the exact filter: the
account's id compared as is, the page read newest first under the settings that
keep it to the account's own rows (:mod:`serving.storage.account_rows`), and a
count that needs no join. The PostgreSQL test of the same name runs it.
"""

from __future__ import annotations

import pytest

from serving.servers.routers.admin import metrics
from serving.storage import account_rows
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


def _settings(pool: _Pool) -> list[str]:
    return [call.args[0] for call in pool.conn.execute.await_args_list]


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
    assert account_rows.NEWEST_FIRST_READ_SETTINGS in _settings(pool)
    # The count needs no users row: an index-only range of the account's rows.
    assert "JOIN users" not in count_sql
    assert "user-1" in count_args


@pytest.mark.asyncio
async def test_the_search_keeps_its_substring_match_and_plan():
    pool = _Pool([_row()])

    await _list(pool, "user_id=user-1")

    page_sql = pool.fetches[0][0]
    assert "l.user_id ILIKE" in page_sql
    assert "l.user_id = $" not in page_sql
    assert "ORDER BY l.timestamp DESC" in page_sql
    assert "l.cost_usd DESC" not in page_sql
    assert account_rows.NEWEST_FIRST_READ_SETTINGS not in _settings(pool)


@pytest.mark.asyncio
@pytest.mark.parametrize("narrower", ["session_id=s-1", "batch_id=batch_a"])
async def test_an_exact_session_or_batch_keeps_the_planners_choice(narrower):
    """Each has an index of its own, narrower than the account's rows."""
    pool = _Pool([_row()])

    await _list(pool, f"account_id=user-1&{narrower}")

    page_sql = pool.fetches[0][0]
    assert "l.user_id = $" in page_sql
    assert "ORDER BY l.timestamp DESC" in page_sql
    assert "l.cost_usd DESC" not in page_sql
    assert account_rows.NEWEST_FIRST_READ_SETTINGS not in _settings(pool)
