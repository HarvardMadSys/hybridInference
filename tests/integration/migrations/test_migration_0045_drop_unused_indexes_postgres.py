"""``0045_drop_unused_indexes``: the indexes go, and the lookups keep one of their own."""

from __future__ import annotations

import importlib

import pytest

from migrations.compat import read_state
from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

PREVIOUS = "0044_route_override_revisions"
REVISION = "0045_drop_unused_indexes"

DROPPED = {
    "idx_spend_counters_period",
    "idx_auth_sessions_jti",
    "idx_auth_sessions_token",
    "idx_users_email",
    "idx_broadcast_recipients_broadcast",
}

#: What serves the lookups instead, and the constraints they enforce.
KEPT = {
    "spend_counters_pkey",
    "auth_sessions_refresh_token_hash_key",
    "users_email_key",
    "email_broadcast_recipients_broadcast_user_uniq",
}

_INDEXES = "SELECT indexname FROM pg_indexes WHERE indexname = ANY($1::text[])"


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def _indexes(conn) -> set[str]:
    return {r["indexname"] for r in await conn.fetch(_INDEXES, [*DROPPED, *KEPT])}


async def test_only_the_unused_indexes_go(scratch):
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        assert await _indexes(conn) == DROPPED | KEPT

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        assert await _indexes(conn) == KEPT
        state = await read_state(conn)
        assert state.revision == REVISION


@pytest.mark.parametrize(
    ("query", "condition"),
    [
        (
            "SELECT cost_usd FROM spend_counters WHERE scope_id = 'p' AND period = 'd:2026-01-01'",
            "((scope_id = 'p'::text) AND (period = 'd:2026-01-01'::text))",
        ),
        ("SELECT id FROM users WHERE email = 'a@example.test'", "(email = 'a@example.test'::text)"),
        (
            "SELECT id FROM auth_sessions WHERE refresh_token_hash = 'h' AND NOT revoked",
            "(refresh_token_hash = 'h'::text)",
        ),
        (
            "SELECT count(*) FROM email_broadcast_recipients WHERE broadcast_id = 'b'",
            "(broadcast_id = 'b'::text)",
        ),
    ],
    ids=["spend", "email", "session", "broadcast"],
)
async def test_the_lookups_still_probe_an_index(scratch, query, condition):
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        await conn.execute("SET enable_seqscan = off")
        plan = "\n".join(r[0] for r in await conn.fetch("EXPLAIN " + query))
    assert f"Index Cond: {condition}" in plan, plan


async def test_its_statements_can_run_again(scratch):
    await mig.upgrade(scratch)
    revision = importlib.import_module(f"migrations.versions.{REVISION}")
    async with mig.connected(scratch) as conn:
        for statement in revision.STATEMENTS:
            await conn.execute(statement)
        assert await _indexes(conn) == KEPT


async def test_a_downgrade_leaves_them_dropped(scratch):
    await mig.upgrade(scratch, REVISION)
    await mig.downgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        assert await _indexes(conn) == KEPT

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        assert await _indexes(conn) == KEPT
