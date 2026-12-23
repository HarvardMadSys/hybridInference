"""Unit tests for ``PostgresOperationalStore.query_users_at_daily_quota``.

These mock the asyncpg pool, so what they check is the row mapping and the
truncation warning. Whether the predicate selects the right rows is a question
only a real database can answer; that is
``tests/integration/serving/storage/test_users_at_daily_quota_postgres.py``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.storage.postgres_operational import PostgresOperationalStore


@pytest.fixture
def pg_conn() -> MagicMock:
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=[])
    return conn


@pytest.fixture
def pg_pool(pg_conn: MagicMock) -> MagicMock:
    pool = MagicMock()

    @asynccontextmanager
    async def _acquire():
        yield pg_conn

    pool.acquire = _acquire
    return pool


@pytest.fixture
def store(pg_pool: MagicMock) -> PostgresOperationalStore:
    return PostgresOperationalStore(pg_pool)


def _row(user_id: str, role: str, spend: float, quota_usd: float) -> dict:
    return {"user_id": user_id, "role": role, "spend_usd": spend, "quota_usd": quota_usd}


class TestResults:
    """Row mapping and truncation."""

    async def test_maps_rows_to_user_role_spend_quota(self, store, pg_conn):
        pg_conn.fetch.side_effect = [[], [_row("u1", "pro", 80.05, 80.0)]]

        rows = await store.query_users_at_daily_quota()

        assert rows == [("u1", "pro", 80.05, 80.0)]

    async def test_truncates_to_limit_and_warns(self, store, pg_conn, caplog):
        pg_conn.fetch.side_effect = [[], [_row(f"u{i}", "free", 20.0, 20.0) for i in range(4)]]

        with caplog.at_level("WARNING"):
            rows = await store.query_users_at_daily_quota(limit=3)

        assert len(rows) == 3
        # Silently dropping the fourth user is the failure mode this guards:
        # nobody would ever learn the list was cut.
        assert any("truncated" in record.getMessage() for record in caplog.records)

    async def test_full_page_without_overflow_does_not_warn(self, store, pg_conn, caplog):
        pg_conn.fetch.side_effect = [[], [_row(f"u{i}", "free", 20.0, 20.0) for i in range(3)]]

        with caplog.at_level("WARNING"):
            rows = await store.query_users_at_daily_quota(limit=3)

        assert len(rows) == 3
        assert not [r for r in caplog.records if "truncated" in r.getMessage()]
