"""An account's month of portraits against PostgreSQL.

What a mock cannot show: that the spend covers every day of the period (from
``user_daily_cost``, whose day is text) and no other, that portraits outside
the period are left out, that a new summary replaces the earlier one, that a
portrait written after the summary marks it out of date, and that the summary
leaves with its account.
"""

from __future__ import annotations

import json
from datetime import date

import pytest
import pytest_asyncio

from serving.admin import user_portrait_summaries as ups
from serving.servers.routers.admin import usage_insights
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

PREFIX = "u-portrait-month-"
# A period no other test writes for: 2001-05-01 .. 2001-05-30.
TODAY = date(2001, 5, 30)


async def _cleanup(pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM user_daily_cost WHERE user_id LIKE $1", f"{PREFIX}%")
        await conn.execute("DELETE FROM users WHERE id LIKE $1", f"{PREFIX}%")
        await conn.execute(
            "DELETE FROM site_settings WHERE key = $1", usage_insights._SETTING_API_KEY
        )


@pytest_asyncio.fixture
async def pool():
    pool = await postgres.create_pool(min_size=1, max_size=4)
    await _cleanup(pool)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO site_settings (key, value, value_type) VALUES ($1, 'sk-test', 'str')",
            usage_insights._SETTING_API_KEY,
        )
    try:
        yield pool
    finally:
        await _cleanup(pool)
        await pool.close()


async def _user(pool, name: str) -> str:
    user_id = f"{PREFIX}{name}"
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, status) VALUES ($1, $2, 'active')",
            user_id,
            f"{name}@portrait-month.example",
        )
    return user_id


async def _spend(pool, user_id: str, day: date, cost: float, requests: int) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_daily_cost (user_id, day, cost_usd, requests) VALUES ($1, $2, $3, $4)",
            user_id,
            day.isoformat(),
            cost,
            requests,
        )


async def _portrait(
    pool,
    user_id: str,
    day: date,
    *,
    status: str = "ok",
    risk: str | None = "none",
    topics: list[str] | None = None,
    stats: dict | None = None,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_portraits "
            "(user_id, day, status, stats, portrait, summary, topics, labels, risk, generated_at) "
            "VALUES ($1, $2, $3, $4::jsonb, $5, '- worked on a parser', $6::text[], "
            "'{student}', $7, NOW() - interval '1 hour')",
            user_id,
            day,
            status,
            json.dumps(stats or {"requests": 10, "cost_usd": 1.5}),
            "A student." if status == "ok" else None,
            topics or [],
            risk if status == "ok" else None,
        )


@pytest.fixture
def model(monkeypatch):
    """The analysis model: answers with the next overview of ``answers``."""
    calls: list[str] = []
    answers = ["First.", "Second."]

    async def _fake(api_key, model, content, **kwargs):
        calls.append(content)
        return json.dumps({"overview": answers[len(calls) - 1], "summary": "- a", "risk": "low"})

    monkeypatch.setattr(usage_insights, "_call_analysis_model", _fake)
    return calls


async def test_the_month_reads_every_day_of_spend_and_the_portraits_of_the_period(pool):
    user = await _user(pool, "numbers")
    await _spend(pool, user, date(2001, 4, 30), 50.0, 100)  # the day before the period
    await _spend(pool, user, date(2001, 5, 1), 0.2, 3)  # under the portrait line
    await _spend(pool, user, date(2001, 5, 20), 4.0, 400)
    await _spend(pool, user, TODAY, 2.0, 200)
    await _portrait(pool, user, date(2001, 4, 30), risk="high", topics=["old"])
    await _portrait(
        pool,
        user,
        date(2001, 5, 20),
        risk="medium",
        topics=["rust", "ci"],
        stats={"models": [{"model": "glm-5.1", "requests": 400}]},
    )
    await _portrait(pool, user, TODAY, status="no_content", topics=["ci"])

    async with pool.acquire() as conn:
        view = await ups.month_view(conn, user, TODAY)

    assert (view["period_start"], view["period_end"]) == (date(2001, 5, 1), TODAY)
    stats = view["stats"]
    assert (stats["active_days"], stats["requests"]) == (3, 603)
    assert stats["cost_usd"] == pytest.approx(6.2)
    assert stats["portrayed_days"] == 2
    assert stats["risk_days"] == {"none": 0, "low": 0, "medium": 1, "high": 0}
    assert stats["topics"] == [{"topic": "ci", "days": 2}, {"topic": "rust", "days": 1}]
    assert stats["models"] == [{"model": "glm-5.1", "requests": 400}]
    assert (view["summary"], view["newer_days"]) == (None, 0)


async def test_a_summary_is_replaced_goes_out_of_date_and_leaves_with_the_account(pool, model):
    user = await _user(pool, "summary")
    await _portrait(pool, user, date(2001, 5, 20), risk="low", topics=["rust"])

    async with pool.acquire() as conn:
        request = await ups.prepare_summary(conn, user, TODAY)
    await ups.write_summary(pool, request, generated_by="admin-1")
    async with pool.acquire() as conn:
        first = await ups.month_view(conn, user, TODAY)
    assert "### 2001-05-20 · risk: low" in model[0]
    assert first["summary"]["overview"] == "First."
    assert (first["summary"]["period_start"], first["summary"]["days"]) == (date(2001, 5, 1), 1)
    assert first["summary"]["generated_by"] == "admin-1"
    assert first["newer_days"] == 0

    # A portrait written after the summary puts it out of date.
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_portraits SET generated_at = NOW() WHERE user_id = $1", user
        )
        assert (await ups.month_view(conn, user, TODAY))["newer_days"] == 1

    async with pool.acquire() as conn:
        request = await ups.prepare_summary(conn, user, TODAY)
    await ups.write_summary(pool, request, generated_by="admin-2")
    async with pool.acquire() as conn:
        second = await ups.month_view(conn, user, TODAY)
        rows = await conn.fetchval(
            "SELECT COUNT(*) FROM user_portrait_summaries WHERE user_id = $1", user
        )
        assert (second["summary"]["overview"], second["newer_days"], rows) == ("Second.", 0, 1)

        await conn.execute("DELETE FROM users WHERE id = $1", user)
        left = await conn.fetchval(
            "SELECT COUNT(*) FROM user_portrait_summaries WHERE user_id = $1", user
        )
    assert left == 0
