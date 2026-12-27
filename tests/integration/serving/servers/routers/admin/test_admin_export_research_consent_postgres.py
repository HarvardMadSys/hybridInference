"""A research export against PostgreSQL: only requests sent after their account consented.

``research_consent=true`` on ``/admin/export/requests`` leaves out an account
that never consented, the requests a consenting account sent before it did,
and a request with no account, and names each account by its id alone.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import Request

from serving.servers.routers.admin import export
from tests.fixtures import postgres
from tests.fixtures.audit import ADMIN_ACTOR
from tests.fixtures.site_reports import install_exports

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
async def pool(consent_policy, monkeypatch):
    install_exports(monkeypatch)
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


async def _records(pool, *, research_consent: bool, include_content: bool = False) -> list[dict]:
    filters = export.ExportFilters(
        start_time=DAY[0],
        end_time=DAY[1],
        research_consent=research_consent,
        include_content=include_content,
    )
    store = AsyncMock()
    response = await export._export_response(
        Request({"type": "http", "method": "GET", "path": "/admin/export/requests"}),
        filters,
        actor=ADMIN_ACTOR,
        pool=pool,
        op_store=store,
        via="direct",
    )
    store.log_admin_action.assert_awaited_once()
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


async def test_a_research_export_with_content_carries_no_client_address(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE api_logs SET metadata = $2::jsonb, request_payload = $3::jsonb "
            "WHERE request_id = $1",
            f"{REQUESTS}at",
            json.dumps({"ip": "203.0.113.7", "surface": "anthropic_messages"}),
            json.dumps({"user": "ada@example.edu", "temperature": 0}),
        )

    def _content(records: list[dict]) -> tuple[dict, dict]:
        [record] = [r for r in records if r["request_id"] == f"{REQUESTS}at"]
        return record["metadata"], record["request_payload"]

    research = await _records(pool, research_consent=True, include_content=True)
    plain = await _records(pool, research_consent=False, include_content=True)
    assert _content(research) == ({"surface": "anthropic_messages"}, {"temperature": 0})
    assert _content(plain) == (
        {"ip": "203.0.113.7", "surface": "anthropic_messages"},
        {"user": "ada@example.edu", "temperature": 0},
    )


async def test_a_distribution_can_narrow_but_never_expand_research_exports(pool, monkeypatch):
    from dataclasses import replace

    from serving.auth import research_consent

    policy = replace(research_consent._policy, eligible=lambda at, received: at == received)
    monkeypatch.setattr(research_consent, "_policy", policy)
    records = await _records(pool, research_consent=True)
    assert [row["request_id"] for row in records] == [f"{REQUESTS}at"]
    assert "research_consent_at" not in records[0]
    monkeypatch.setattr(research_consent, "_policy", None)
    assert not await _records(pool, research_consent=True, include_content=True)
    assert len(await _records(pool, research_consent=False)) == 5
