"""The daily user portraits against PostgreSQL: one day's scan, end to end.

What a mock cannot show: which accounts a day's scan picks, the stats its SQL
measures, that probes and other days are left out, that an account without
stored prompts gets stats only, that a failed account is retried and a done
one is not, and that the portraits leave with their account.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import HTTPException

from serving.admin import user_portraits
from serving.servers.routers.admin import usage_insights
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

PREFIX = "u-portrait-"
# A day no other test writes requests for: the scan reads every account of it.
DAY = date(2001, 3, 4)


async def _cleanup(pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM api_logs WHERE request_id LIKE 'portrait-%'")
        await conn.execute("DELETE FROM users WHERE id LIKE $1", f"{PREFIX}%")
        await conn.execute("DELETE FROM user_portrait_runs WHERE day = $1", DAY)
        await conn.execute(
            "DELETE FROM site_settings WHERE key = ANY($1::text[])",
            [usage_insights._SETTING_API_KEY, user_portraits.SETTING_MODEL],
        )


@pytest_asyncio.fixture
async def pool():
    pool = await postgres.create_pool(min_size=1, max_size=8)
    await _cleanup(pool)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO site_settings (key, value, value_type) VALUES "
            "($1, 'sk-test', 'str'), ($2, 'portrait-model', 'str')",
            usage_insights._SETTING_API_KEY,
            user_portraits.SETTING_MODEL,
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
            f"{name}@portrait.example",
        )
    return user_id


_seq = 0


async def _request(
    pool,
    user_id: str,
    at: datetime,
    *,
    text: str | None = "please fix my parser",
    probe: bool = False,
    status: int = 200,
) -> None:
    global _seq
    _seq += 1
    metadata = {"user_agent": "claude-cli/2.0"}
    if probe:
        metadata["synthetic_probe"] = "true"
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO api_logs (request_id, timestamp, model_id, provider, user_id, "
            "status_code, prompt_tokens, completion_tokens, cost_usd, session_id, metadata, "
            "request_payload, prompt) "
            "VALUES ($1, $2, 'glm-5.1', 'zhipu', $3, $4, 100, 10, 0.01, 's1', $5::jsonb, "
            "$6::jsonb, $7)",
            f"portrait-{_seq}",
            at,
            user_id,
            status,
            json.dumps(metadata),
            json.dumps({"model": "glm-5.1"}) if text else None,
            json.dumps([{"role": "user", "content": text}]) if text else None,
        )


def _at(hour: int, day: date = DAY) -> datetime:
    return datetime(day.year, day.month, day.day, hour, 15, tzinfo=UTC)


@pytest.fixture
def model(monkeypatch):
    """The analysis model: answers per account, fails for those named in ``fail``."""
    calls: list[dict] = []
    fail: set[str] = set()

    async def _fake(api_key, model, content, **kwargs):
        calls.append({"api_key": api_key, "model": model, "content": content, **kwargs})
        if any(name in content for name in fail):
            raise HTTPException(502, "Analysis model returned an error (HTTP 500): boom")
        return json.dumps(
            {
                "portrait": "A developer working on a parser.",
                "summary": ["Fixed a parser", "Ran tests"],
                "topics": ["Parsers", "python", "parsers"],
                "risk": "low",
                "concerns": "Many retries.",
            }
        )

    monkeypatch.setattr(usage_insights, "_call_analysis_model", _fake)
    return calls, fail


async def _portraits(pool) -> dict[str, dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM user_portraits WHERE user_id LIKE $1 AND day = $2", f"{PREFIX}%", DAY
        )
    return {row["user_id"]: dict(row) for row in rows}


async def test_a_day_is_scanned_once_per_active_account(pool, model):
    calls, _ = model
    busy = await _user(pool, "busy")
    quiet = await _user(pool, "quiet")
    nocontent = await _user(pool, "nocontent")
    other_day = await _user(pool, "otherday")
    for hour in (1, 1, 2, 9):
        await _request(pool, busy, _at(hour))
    await _request(pool, busy, _at(3), status=500)
    await _request(pool, busy, _at(4), probe=True, text="probe text must not be read")
    await _request(pool, quiet, _at(12), text="translate this")
    await _request(pool, nocontent, _at(5), text=None)
    await _request(pool, other_day, _at(5, DAY + timedelta(days=1)))

    result = await user_portraits.run_day(pool, DAY, triggered_by="admin-1")

    assert result is not None
    assert (result.users_total, result.users_done, result.users_failed) == (3, 3, 0)
    stored = await _portraits(pool)
    assert set(stored) == {busy, quiet, nocontent}

    row = stored[busy]
    assert row["status"] == "ok"
    assert row["portrait"] == "A developer working on a parser."
    assert row["summary"] == "- Fixed a parser\n- Ran tests"
    assert row["topics"] == ["parsers", "python"]
    assert (row["risk"], row["concerns"], row["model"]) == (
        "low",
        "Many retries.",
        "portrait-model",
    )
    stats = json.loads(row["stats"]) if isinstance(row["stats"], str) else row["stats"]
    # The probe is not counted; the failed request is.
    assert stats["requests"] == 5
    assert stats["errors"] == 1
    assert stats["active_hours"] == 4
    assert stats["prompt_tokens"] == 500
    assert stats["models"] == [{"model": "glm-5.1", "requests": 5}]
    assert stats["clients"] == [{"client": "claude-cli/2.0", "requests": 5}]

    # No stored prompts: stats only, and no model call for it.
    assert stored[nocontent]["status"] == "no_content"
    assert stored[nocontent]["portrait"] is None
    assert len(calls) == 2
    assert all("probe text must not be read" not in c["content"] for c in calls)
    assert all(c["system_prompt"] == user_portraits.SYSTEM_PROMPT for c in calls)

    async with pool.acquire() as conn:
        run = await conn.fetchrow("SELECT * FROM user_portrait_runs WHERE day = $1", DAY)
    assert run["finished_at"] is not None
    assert (run["users_total"], run["users_done"], run["triggered_by"]) == (3, 3, "admin-1")


async def test_a_failed_account_is_retried_and_a_done_one_is_not(pool, model):
    calls, fail = model
    good = await _user(pool, "good")
    flaky = await _user(pool, "flaky")
    await _request(pool, good, _at(8), text="write a poem")
    await _request(pool, flaky, _at(8), text="FLAKY request")
    fail.add("FLAKY")

    first = await user_portraits.run_day(pool, DAY)
    assert (first.users_done, first.users_failed) == (1, 1)
    stored = await _portraits(pool)
    assert stored[flaky]["status"] == "error"
    assert "boom" in stored[flaky]["error"]

    fail.clear()
    calls.clear()
    second = await user_portraits.run_day(pool, DAY)
    assert (second.users_done, second.users_failed, second.users_skipped) == (2, 0, 1)
    assert len(calls) == 1 and "FLAKY" in calls[0]["content"]
    assert (await _portraits(pool))[flaky]["status"] == "ok"

    calls.clear()
    await user_portraits.run_day(pool, DAY, force=True)
    assert len(calls) == 2


async def test_the_earlier_portrait_is_handed_to_the_model(pool, model):
    calls, _ = model
    user = await _user(pool, "returning")
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_portraits (user_id, day, status, portrait) "
            "VALUES ($1, $2, 'ok', 'Earlier: a student of chemistry.')",
            user,
            DAY - timedelta(days=3),
        )
    await _request(pool, user, _at(10))

    await user_portraits.run_day(pool, DAY)

    assert "Earlier portrait: Earlier: a student of chemistry." in calls[0]["content"]


async def test_no_key_no_run(pool, model):
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM site_settings WHERE key = $1", usage_insights._SETTING_API_KEY
        )
    with pytest.raises(user_portraits.PortraitsUnavailable):
        await user_portraits.run_day(pool, DAY)


async def test_the_schedule_scans_yesterday_once(pool, model, monkeypatch):
    user = await _user(pool, "scheduled")
    await _request(pool, user, _at(6))
    now = datetime(DAY.year, DAY.month, DAY.day, tzinfo=UTC) + timedelta(days=1, hours=3)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO site_settings (key, value, value_type) VALUES ($1, 'true', 'bool') "
            "ON CONFLICT (key) DO UPDATE SET value = 'true'",
            user_portraits.SETTING_ENABLED,
        )
    try:
        ran: list[date] = []
        real_run_day = user_portraits.run_day

        async def _counting(pool_, day, **kwargs):
            ran.append(day)
            return await real_run_day(pool_, day, **kwargs)

        monkeypatch.setattr(user_portraits, "run_day", _counting)
        await user_portraits.scheduled_job(pool, now=now)
        await user_portraits.scheduled_job(pool, now=now + timedelta(hours=1))
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM site_settings WHERE key = $1", user_portraits.SETTING_ENABLED
            )

    assert ran == [DAY]
    assert (await _portraits(pool))[user]["status"] == "ok"


async def test_portraits_leave_with_their_account(pool, model):
    user = await _user(pool, "leaving")
    await _request(pool, user, _at(7))
    await user_portraits.run_day(pool, DAY)
    assert user in await _portraits(pool)

    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM api_logs WHERE user_id = $1", user)
        await conn.execute("DELETE FROM users WHERE id = $1", user)

    assert user not in await _portraits(pool)
