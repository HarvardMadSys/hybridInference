"""The Responses store's retention purge, without a database.

``tests/integration/serving/storage/test_postgres_responses_store.py`` runs the purge
against PostgreSQL.
"""

from __future__ import annotations

from typing import Any

from serving.storage import responses_store


class _Conn:
    def __init__(self, *, deleted: list[int] | None = None) -> None:
        self.deleted = list(deleted or [])
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        return f"DELETE {self.deleted.pop(0)}"


class _Pool:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn

    def acquire(self) -> Any:
        conn = self.conn

        class _Acquired:
            async def __aenter__(self) -> _Conn:
                return conn

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Acquired()


async def test_the_purge_deletes_in_batches_until_one_comes_back_short():
    conn = _Conn(deleted=[2, 2, 1])

    assert await responses_store.purge_expired(_Pool(conn), batch=2) == 5

    assert [args for _, args in conn.executed] == [(30, 2)] * 3


async def test_the_purge_keeps_responses_for_30_days_by_default():
    conn = _Conn(deleted=[0])

    assert await responses_store.purge_expired(_Pool(conn)) == 0

    assert conn.executed == [(responses_store._PURGE_SQL, (30, responses_store.PURGE_BATCH))]
    assert responses_store.RETENTION_DAYS == 30


async def test_the_hourly_job_never_raises(caplog):
    class _Broken:
        def acquire(self) -> Any:
            raise RuntimeError("pool closed")

    await responses_store.retention_job(_Broken())

    assert "responses_retention failed" in caplog.text
