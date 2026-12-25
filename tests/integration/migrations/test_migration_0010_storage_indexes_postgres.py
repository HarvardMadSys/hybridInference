"""``0010_storage_indexes``: the indexes it builds concurrently, and their interrupted builds.

A build waits for the transactions older than it, a long one stops it after the
bounded wait, and it leaves an invalid index behind, which the next run drops
and builds again.
"""

from __future__ import annotations

import asyncio

import pytest

from migrations import LOCK_NOT_AVAILABLE, sqlstate
from migrations.compat import read_state
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

PREVIOUS = "0009_route_catalog"
REVISION = "0010_storage_indexes"

_INDEXES = """
    SELECT c.relname, i.indisvalid, pg_get_indexdef(i.indexrelid) AS definition
    FROM pg_index AS i JOIN pg_class AS c ON c.oid = i.indexrelid
    WHERE c.relname = ANY($1::text[])
"""


async def _indexes(database: str, *names: str) -> dict[str, tuple[bool, str]]:
    async with mig.connected(database) as conn:
        return {
            r["relname"]: (r["indisvalid"], r["definition"])
            for r in await conn.fetch(_INDEXES, list(names))
        }


async def _revision(database: str) -> str | None:
    async with mig.connected(database) as conn:
        return (await read_state(conn)).revision


async def test_a_long_transaction_stops_the_build_and_the_rerun_finishes_it():
    """A concurrent build waits for older transactions; past the bounded wait it fails.

    The revision is then not recorded and the index it began is left invalid --
    maintained, never read. Sign-ins go on while it waits. The next run drops
    the invalid index and builds it again.
    """
    async with mig.migrated_database(PREVIOUS) as scratch:
        reader = await postgres.connect(database=scratch)
        # A snapshot older than the build, held to the end of the transaction, as
        # pg_dump holds one.
        reading = reader.transaction(isolation="repeatable_read")
        await reading.start()
        writer = await postgres.connect(database=scratch)
        try:
            await reader.execute("SELECT count(*) FROM auth_sessions")
            run = asyncio.ensure_future(mig.upgrade(scratch, REVISION))
            for _ in range(200):
                if await writer.fetchval(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE query LIKE 'CREATE INDEX CONCURRENTLY%' AND wait_event_type = 'Lock'"
                ):
                    break
                await asyncio.sleep(0.025)
            else:
                raise AssertionError("the build never waited")
            loop = asyncio.get_running_loop()
            started = loop.time()
            await asyncio.wait_for(
                writer.execute(
                    "INSERT INTO auth_sessions (id, user_id, refresh_token_hash, sid, expires_at) "
                    "VALUES ('as-1', 'u-1', 'h-1', 's-1', NOW() + INTERVAL '1 day')"
                ),
                2,
            )
            write_waited = loop.time() - started
            with pytest.raises(Exception) as caught:
                await asyncio.wait_for(run, 30)
        finally:
            await reading.rollback()
            await reader.close()
            await writer.close()

        assert write_waited < 1
        assert sqlstate(caught.value) == LOCK_NOT_AVAILABLE
        assert await _revision(scratch) == PREVIOUS
        ((valid, _),) = (await _indexes(scratch, "idx_auth_sessions_user_sid")).values()
        assert not valid

        await mig.upgrade(scratch, REVISION)

        ((valid, _),) = (await _indexes(scratch, "idx_auth_sessions_user_sid")).values()
        assert valid
        assert await _revision(scratch) == REVISION


async def test_the_usage_rollup_deletes_a_day_through_its_index():
    """The refill deletes each day before it counts it again: a probe, not a table read."""
    async with mig.migrated_database(REVISION) as scratch, mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO user_usage_daily (user_id, day, request_count, total_tokens) "
            "SELECT 'u-' || u, CURRENT_DATE - d, 1, 1 "
            "FROM generate_series(1, 50) AS u, generate_series(1, 100) AS d"
        )
        await conn.execute("ANALYZE user_usage_daily")
        plan = "\n".join(
            r[0]
            for r in await conn.fetch(
                "EXPLAIN DELETE FROM user_usage_daily WHERE day = CURRENT_DATE - 7"
            )
        )
    assert "idx_user_usage_daily_day" in plan, plan


async def test_lookups_by_account_are_still_index_scans_of_the_account():
    query = "SELECT request_id FROM api_logs WHERE user_id = 'u-1' ORDER BY timestamp DESC LIMIT 20"
    async with mig.migrated_database(REVISION) as scratch, mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp) "
            "SELECT 'r-' || g, 'm', 'p', 'u-' || (g % 50), NOW() - g * INTERVAL '1 minute' "
            "FROM generate_series(1, 5000) AS g"
        )
        await conn.execute("ANALYZE api_logs")
        await conn.execute("SET enable_seqscan = off")
        await conn.execute("SET enable_bitmapscan = off")
        plan = "\n".join(r[0] for r in await conn.fetch("EXPLAIN " + query))
    assert "idx_api_logs_user_cost" in plan, plan
