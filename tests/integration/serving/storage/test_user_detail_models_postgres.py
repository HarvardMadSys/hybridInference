"""The admin details' ``models_used`` against PostgreSQL: the account's newest requests only.

``models_used`` names the models of the account's newest
``USER_DETAIL_MODELS_WINDOW`` requests of the last 30 days (made small here, so
a test can pass it), and ``models_used_capped`` says it made more. Read through
the account's own rows newest first: a busy account's month of requests, which
a ``DISTINCT`` over all of them read in seconds, is never read for it.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from serving.storage import account_rows, postgres_log
from serving.storage.postgres_log import PostgresLogStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

WINDOW = 5


@pytest_asyncio.fixture
async def pool(monkeypatch):
    monkeypatch.setattr(postgres_log, "USER_DETAIL_MODELS_WINDOW", WINDOW)
    pool = await postgres.create_pool(min_size=1, max_size=4)
    users: list[str] = []
    try:
        yield pool, users
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM api_logs WHERE user_id = ANY($1::text[])", users)
        await pool.close()


async def _account(pool, users: list[str], requests: list[tuple[str, timedelta]]) -> str:
    """A new account with *requests*: each its model and how long ago it was made."""
    user = f"u-models-{uuid.uuid4().hex[:10]}"
    users.append(user)
    now = datetime.now(UTC)
    async with pool.acquire() as conn:
        await conn.executemany(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, "
            "status_code) VALUES ($1, $2, 'p', $3, $4, 200)",
            [
                (f"{user}-{i:03d}", model, user, now - ago)
                for i, (model, ago) in enumerate(requests)
            ],
        )
    return user


def _log(pool) -> PostgresLogStore:
    return PostgresLogStore(pool, fence_secret=postgres.FENCE_SECRET)


async def test_the_models_of_the_last_30_days_are_named_once_each_sorted(pool):
    pool, users = pool
    user = await _account(
        pool,
        users,
        [
            ("m-b", timedelta(hours=1)),
            ("m-a", timedelta(hours=2)),
            ("m-a", timedelta(days=3)),
            ("m-old", timedelta(days=31)),
        ],
    )

    detail = await _log(pool).get_user_detail_usage(user)

    assert (detail["models_used"], detail["models_used_capped"]) == (["m-a", "m-b"], False)
    assert detail["last_request_at"] is not None


async def test_a_busy_account_names_the_models_of_its_newest_requests(pool):
    pool, users = pool
    newest = [("m-new", timedelta(minutes=i)) for i in range(1, WINDOW + 1)]
    user = await _account(pool, users, [*newest, ("m-earlier", timedelta(days=2))])

    detail = await _log(pool).get_user_detail_usage(user)
    key_detail = await _log(pool).get_key_detail_usage(user)

    assert (detail["models_used"], detail["models_used_capped"]) == (["m-new"], True)
    assert (key_detail["models_used"], key_detail["models_used_capped"]) == (["m-new"], True)


async def test_a_window_exactly_full_is_not_capped(pool):
    pool, users = pool
    user = await _account(pool, users, [("m-a", timedelta(minutes=i)) for i in range(WINDOW)])

    detail = await _log(pool).get_user_detail_usage(user)

    assert (detail["models_used"], detail["models_used_capped"]) == (["m-a"], False)


async def test_it_reads_the_accounts_own_rows_and_no_further_than_the_window(pool):
    """Through ``idx_api_logs_user_cost`` newest first, whatever the planner estimates."""
    pool, users = pool
    user = await _account(
        pool, users, [("m-a", timedelta(minutes=i)) for i in range(1, 4 * WINDOW + 1)]
    )
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        await conn.execute(account_rows.NEWEST_FIRST_READ_SETTINGS)
        plan = await conn.fetchval(
            f"EXPLAIN (ANALYZE, FORMAT JSON) {postgres_log._user_detail_models_sql()}", user
        )

    def scans(node):
        if node.get("Relation Name") == "api_logs":
            yield node
        for child in node.get("Plans", ()):
            yield from scans(child)

    found = list(scans(json.loads(plan)[0]["Plan"]))
    assert len(found) == 2, found
    assert {scan.get("Index Name") for scan in found} == {"idx_api_logs_user_cost"}
    assert all(scan["Actual Rows"] <= WINDOW + 1 for scan in found), found
