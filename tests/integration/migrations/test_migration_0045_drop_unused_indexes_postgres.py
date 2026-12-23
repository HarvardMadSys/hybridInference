"""``0045_drop_unused_indexes``: the indexes go, and the lookups keep one of their own."""

from __future__ import annotations

import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

REVISION = "0045_drop_unused_indexes"


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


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
