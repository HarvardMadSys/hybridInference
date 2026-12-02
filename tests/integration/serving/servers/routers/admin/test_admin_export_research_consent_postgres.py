"""A research export against PostgreSQL: only requests sent after their account consented.

``research_consent=true`` on ``/admin/export/requests`` leaves out an account
that never consented, the requests a consenting account sent before it did,
and a request with no account, and names each account by its id alone.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import Request

from serving.servers.routers.admin import export
from tests.fixtures import postgres
from tests.fixtures.audit import ADMIN_ACTOR

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

PREFIX = "u-research-export-"
REQUESTS = "req-research-export-"
CONSENTED = datetime(2031, 1, 1, 12, 0, tzinfo=UTC)
DAY = (datetime(2031, 1, 1, tzinfo=UTC), datetime(2031, 1, 1, 23, 59, 59, tzinfo=UTC))


async def _cleanup(pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM api_logs WHERE request_id LIKE $1", f"{REQUESTS}%")
        await conn.execute("DELETE FROM users WHERE id LIKE $1", f"{PREFIX}%")


@pytest_asyncio.fixture
async def pool():
    pool = await postgres.create_pool(min_size=1, max_size=3)
    await _cleanup(pool)
    async with pool.acquire() as conn:
        await conn.executemany(
            "INSERT INTO users (id, email, user_name, signup_consent, research_consent_at) "
            "VALUES ($1, $2, $3, $4, $5)",
            [
                (f"{PREFIX}consented", "consented@example.edu", "Ada", "terms", CONSENTED),
                (f"{PREFIX}declined", "declined@example.edu", "Bo", "terms", None),
            ],
        )
        await conn.executemany(
            "INSERT INTO api_logs (request_id, user_id, model_id, provider, timestamp) "
            "VALUES ($1, $2, 'm', 'p', $3)",
            [
                (f"{REQUESTS}before", f"{PREFIX}consented", CONSENTED - timedelta(hours=1)),
                (f"{REQUESTS}at", f"{PREFIX}consented", CONSENTED),
                (f"{REQUESTS}after", f"{PREFIX}consented", CONSENTED + timedelta(hours=1)),
                (f"{REQUESTS}declined", f"{PREFIX}declined", CONSENTED + timedelta(hours=1)),
                (f"{REQUESTS}anonymous", None, CONSENTED + timedelta(hours=1)),
            ],
        )
    try:
        yield pool
    finally:
        await _cleanup(pool)
        await pool.close()


async def _records(pool, *, research_consent: bool) -> list[dict]:
    filters = export.ExportFilters(
        start_time=DAY[0], end_time=DAY[1], research_consent=research_consent
    )
    db_logger = SimpleNamespace(pool=pool, log_admin_action=AsyncMock())
    response = await export._export_response(
        Request({"type": "http", "method": "GET", "path": "/admin/export/requests"}),
        filters,
        actor=ADMIN_ACTOR,
        db_logger=db_logger,
        via="direct",
    )
    body = "".join([chunk async for chunk in response.body_iterator])
    return [json.loads(line) for line in body.splitlines() if line]


async def _export(pool, *, research_consent: bool) -> list[str]:
    records = await _records(pool, research_consent=research_consent)
    return sorted(r["request_id"].removeprefix(REQUESTS) for r in records)


async def test_a_research_export_takes_only_requests_sent_after_consent(pool):
    assert await _export(pool, research_consent=True) == ["after", "at"]


async def test_an_export_that_is_not_for_research_takes_every_request(pool):
    assert await _export(pool, research_consent=False) == [
        "after",
        "anonymous",
        "at",
        "before",
        "declined",
    ]


async def test_a_research_export_names_accounts_by_id_alone(pool):
    research = await _records(pool, research_consent=True)
    plain = await _records(pool, research_consent=False)

    assert {(r["user_id"], r["user_name"], r["user_email"]) for r in research} == {
        (f"{PREFIX}consented", None, None)
    }
    # The export that is not for research keeps naming them.
    assert ("Ada", "consented@example.edu") in {(r["user_name"], r["user_email"]) for r in plain}
