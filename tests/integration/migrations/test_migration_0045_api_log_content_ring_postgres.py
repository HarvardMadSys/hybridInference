"""``0045_api_log_content_ring``: the content ring, ``api_logs_full`` and the two functions."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

VERSION_TABLE = "hybridinference_alembic_version"
REVISION = "0045_api_log_content_ring"
PREVIOUS = "0044_route_override_revisions"
TABLES = ("api_log_content", "api_log_messages", "api_log_tool_sets")

#: The columns of a relation, in order, with their types.
_COLUMNS = """
SELECT a.attname, format_type(a.atttypid, a.atttypmod)
FROM pg_attribute a
WHERE a.attrelid = $1::regclass AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""

#: How the release before this one writes a row with its content.
_INLINE_ROW = (
    "INSERT INTO api_logs (request_id, model_id, provider, user_id, prompt, response, "
    "request_payload, tools) VALUES ($1, 'm', 'p', 'u1', $2, $3, $4::jsonb, $5::jsonb)"
)


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def _columns(conn, relation: str) -> list[tuple[str, str]]:
    return [tuple(row) for row in await conn.fetch(_COLUMNS, relation)]


async def test_the_view_has_every_api_logs_column_in_order():
    """A column added to ``api_logs`` later must be added to ``api_logs_full`` in the same revision."""
    conn = await postgres.connect()
    try:
        table, view = await _columns(conn, "api_logs"), await _columns(conn, "api_logs_full")
    finally:
        await conn.close()

    assert view == table
    assert {"prompt", "response", "request_payload", "tools"} <= {name for name, _ in view}


async def test_each_table_is_sixteen_slots_with_its_keys(scratch):
    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        bounds = {
            table: await conn.fetch(
                "SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) AS bound "
                "FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                "WHERE i.inhparent = $1::regclass ORDER BY c.relname",
                table,
            )
            for table in TABLES
        }
        keys = {
            table: await conn.fetchval(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = $1::regclass AND contype = 'p'",
                table,
            )
            for table in TABLES
        }
        content_indexes = await conn.fetchval(
            "SELECT array_agg(indexdef ORDER BY indexname) FROM pg_indexes "
            "WHERE tablename = 'api_log_content' AND indexname LIKE 'idx_%'"
        )
        inline_indexes = await conn.fetch(
            "SELECT c.relname, i.indisvalid "
            "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname IN ("
            "  'idx_api_logs_inline_payload_ts', 'idx_api_logs_inline_payload_user_ts'"
            ") ORDER BY c.relname"
        )
        partitioned_by = await conn.fetchval(
            "SELECT pg_get_partkeydef('api_log_content'::regclass)"
        )
        ring_aware_col = await conn.fetchrow(
            "SELECT data_type, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_schema = 'public' "
            "  AND table_name = 'user_usage_daily_coverage' "
            "  AND column_name = 'content_ring_aware'"
        )

    for table in TABLES:
        assert [(r["relname"], r["bound"]) for r in bounds[table]] == [
            (f"{table}_s{slot:02d}", f"FOR VALUES IN ('{slot}')") for slot in range(16)
        ]
    assert keys == {
        "api_log_content": "PRIMARY KEY (slot, log_id)",
        "api_log_messages": "PRIMARY KEY (slot, day, user_key, hash)",
        "api_log_tool_sets": "PRIMARY KEY (slot, day, user_key, hash)",
    }
    assert partitioned_by == "LIST (slot)"
    assert content_indexes == [
        "CREATE INDEX idx_api_log_content_day ON ONLY public.api_log_content USING btree (day)",
        "CREATE INDEX idx_api_log_content_payload_ts ON ONLY public.api_log_content "
        "USING btree (logged_at DESC) WHERE ((request_payload IS NOT NULL) AND (user_key <> ''::text))",
        "CREATE INDEX idx_api_log_content_payload_user_ts ON ONLY public.api_log_content "
        "USING btree (user_key, logged_at DESC) WHERE (request_payload IS NOT NULL)",
        "CREATE INDEX idx_api_log_content_user ON ONLY public.api_log_content USING btree (user_key)",
    ]
    assert [(r["relname"], r["indisvalid"]) for r in inline_indexes] == [
        ("idx_api_logs_inline_payload_ts", True),
        ("idx_api_logs_inline_payload_user_ts", True),
    ]
    assert dict(ring_aware_col) == {
        "data_type": "boolean",
        "is_nullable": "NO",
        "column_default": "false",
    }


async def test_a_rows_slot_is_its_utc_day_number_modulo_sixteen(scratch):
    await mig.upgrade(scratch, REVISION)
    moments = [
        dt.datetime(1970, 1, 1, tzinfo=dt.UTC),
        dt.datetime(2026, 12, 12, 23, 59, 59, tzinfo=dt.UTC),
        dt.datetime(2026, 12, 13, 0, 0, tzinfo=dt.UTC),
        # 22:30 in New York is already the next day in UTC.
        dt.datetime(2026, 12, 12, 22, 30, tzinfo=dt.timezone(dt.timedelta(hours=-5))),
        dt.datetime(1969, 12, 31, 12, tzinfo=dt.UTC),
    ]

    async with mig.connected(scratch) as conn:
        await conn.execute("SET TIME ZONE 'America/New_York'")
        slots = [await conn.fetchval("SELECT api_log_content_slot($1)", m) for m in moments]
        volatility = await conn.fetchval(
            "SELECT provolatile::text FROM pg_proc WHERE proname = 'api_log_content_slot'"
        )

    epoch = dt.date(1970, 1, 1)
    assert slots == [(m.astimezone(dt.UTC).date() - epoch).days % 16 for m in moments]
    assert slots[-1] == 15
    assert volatility == "i"


async def test_rows_the_previous_release_wrote_read_the_same_through_the_view(scratch):
    """Its content stays in its own columns, which the view returns as they are."""
    prompt = json.dumps([{"role": "user", "content": "héllo"}])
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await conn.execute(_INLINE_ROW, "old", prompt, '{"text": "hi"}', '{"model": "m"}', "[1]")

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        # And the release before this one keeps writing that way after the upgrade.
        await conn.execute(_INLINE_ROW, "rollback", prompt, "r", "{}", None)
        rows = {
            row["request_id"]: tuple(row)[1:]
            for row in await conn.fetch(
                "SELECT request_id, prompt, response, request_payload, tools "
                "FROM api_logs_full ORDER BY request_id"
            )
        }
        table = await conn.fetch("SELECT * FROM api_logs ORDER BY request_id")
        view = await conn.fetch("SELECT * FROM api_logs_full ORDER BY request_id")

    assert rows == {
        "old": (prompt, '{"text": "hi"}', '{"model": "m"}', "[1]"),
        "rollback": (prompt, "r", "{}", None),
    }
    assert [tuple(r) for r in view] == [tuple(r) for r in table]


async def test_expire_on_an_empty_ring_does_nothing(scratch):
    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        today_utc = await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
        expired = await conn.fetch("SELECT * FROM api_log_content_expire($1)", today_utc)
        with pytest.raises(Exception, match="needs a cutoff day"):
            await conn.fetch("SELECT * FROM api_log_content_expire(NULL)")
        with pytest.raises(Exception, match="cannot be after today UTC"):
            await conn.fetch(
                "SELECT * FROM api_log_content_expire($1)",
                today_utc + dt.timedelta(days=1),
            )

    assert expired == []


async def test_erasure_gate_blocks_older_releases_once_ring_holds_data(scratch):
    """Older erasers work while the ring is empty, and fail closed once ring content exists."""
    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        await conn.execute(_INLINE_ROW, "before-ring", "p", "r", "{}", None)
        # Before any ring-writing release has written content, an older
        # worker's hard_delete_user_data (fence + api_logs DELETE) succeeds.
        async with conn.transaction():
            await conn.execute("INSERT INTO erasure_fence (account_digest) VALUES ('old-ok')")
            await conn.execute("DELETE FROM api_logs WHERE user_id = 'u1'")

        # Once the ring holds content, an older worker's erasure fails closed
        # and rolls back the tombstone so no ring data is left orphaned.
        await conn.execute(
            "INSERT INTO api_log_messages (slot, day, user_key, hash, body) "
            "VALUES (0, DATE '2026-12-07', 'u2', '\\x01'::bytea, '{}')"
        )
        with pytest.raises(Exception, match="requires a release that purges the content ring"):
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO erasure_fence (account_digest) VALUES ('old-blocked')"
                )
                await conn.execute("DELETE FROM api_logs WHERE user_id = 'u2'")
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM erasure_fence WHERE account_digest = 'old-blocked'"
            )
            == 0
        )

        # Standalone fence inserts and non-erasure api_logs deletes (such as
        # daily prune) are unaffected.
        await conn.execute("INSERT INTO erasure_fence (account_digest) VALUES ('standalone')")
        await conn.execute("DELETE FROM api_logs WHERE request_id = 'nonexistent'")

        # A ring-aware worker declares hybridinference.ring_erasure = 'on' and succeeds.
        async with conn.transaction():
            await conn.execute("SELECT set_config('hybridinference.ring_erasure', 'on', true)")
            await conn.execute("INSERT INTO erasure_fence (account_digest) VALUES ('new-ok')")
            await conn.execute("DELETE FROM api_logs WHERE user_id = 'u2'")
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM erasure_fence WHERE account_digest = 'new-ok'"
            )
            == 1
        )


async def test_rollup_coverage_backfills_pre_ring_days_without_hiding_rollback_days(scratch):
    """Pre-ring coverage days become TRUE on upgrade; rollback days with ring tools stay FALSE."""
    pre_ring_day = dt.date(2026, 12, 1)
    no_ring_day = dt.date(2026, 12, 2)
    rollback_day = dt.date(2026, 12, 7)

    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO user_usage_daily_coverage (day, definition, usage_definition) "
            "VALUES ($1, 'def', 'udef')",
            pre_ring_day,
        )

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        assert (
            await conn.fetchval(
                "SELECT content_ring_aware FROM user_usage_daily_coverage WHERE day = $1",
                pre_ring_day,
            )
            is True
        )
        # Simulate a rollback: an older worker omits content_ring_aware (defaults to FALSE)
        # on a day whose ring slot holds tool sets, and on another day without ring tool sets.
        rollback_slot = await conn.fetchval(
            "SELECT api_log_content_slot(($1::timestamp AT TIME ZONE 'UTC'))", rollback_day
        )
        await conn.execute(
            "INSERT INTO api_log_content (slot, day, log_id, user_key, tool_set_hash) "
            "VALUES ($1, $2, -100, 'u1', '\\x01'::bytea)",
            rollback_slot,
            rollback_day,
        )
        await conn.execute(
            "INSERT INTO user_usage_daily_coverage (day, definition, usage_definition) "
            "VALUES ($1, 'def', 'udef'), ($2, 'def', 'udef')",
            no_ring_day,
            rollback_day,
        )
        assert (
            await conn.fetchval(
                "SELECT content_ring_aware FROM user_usage_daily_coverage WHERE day = $1",
                rollback_day,
            )
            is False
        )
        rewound = await conn.execute(
            f"UPDATE {VERSION_TABLE} SET version_num = '{PREVIOUS}' "
            f"WHERE version_num = '{REVISION}'"
        )
    assert rewound == "UPDATE 1"

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        flags = {
            r["day"]: r["content_ring_aware"]
            for r in await conn.fetch(
                "SELECT day, content_ring_aware FROM user_usage_daily_coverage"
            )
        }
    assert flags == {
        pre_ring_day: True,
        no_ring_day: True,
        rollback_day: False,
    }


async def test_the_revision_can_run_twice(scratch):
    """A downgrade keeps everything; the next upgrade finds it and goes on."""
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO api_log_messages (slot, day, user_key, hash, body) "
            "VALUES (0, DATE '2026-12-07', 'u1', '\\x00'::bytea, '{}')"
        )
        rewound = await conn.execute(
            f"UPDATE {VERSION_TABLE} SET version_num = '{PREVIOUS}' "
            f"WHERE version_num = '{REVISION}'"
        )
    assert rewound == "UPDATE 1"

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        kept = await conn.fetchval("SELECT count(*) FROM api_log_messages")
        view = await _columns(conn, "api_logs_full")
        table = await _columns(conn, "api_logs")
    assert kept == 1
    assert view == table
