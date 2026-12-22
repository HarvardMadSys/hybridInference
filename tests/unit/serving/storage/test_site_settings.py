"""Tests for OperationalStore site_settings methods."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.storage.postgres_operational import PostgresOperationalStore


@pytest.fixture
def pg_conn():
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=[])
    conn.fetchrow = AsyncMock(return_value=None)
    conn.execute = AsyncMock(return_value="INSERT 0 1")
    return conn


@pytest.fixture
def pg_pool(pg_conn):
    pool = MagicMock()

    @asynccontextmanager
    async def _acquire():
        yield pg_conn

    pool.acquire = _acquire
    return pool


@pytest.fixture
def store(pg_pool):
    return PostgresOperationalStore(pg_pool)


class TestListSettings:
    async def test_returns_all_rows(self, store, pg_conn):
        pg_conn.fetch.return_value = [
            {"key": "a", "value": "true", "value_type": "bool"},
            {"key": "b", "value": "5", "value_type": "int"},
        ]
        results = await store.list_settings()
        assert len(results) == 2
