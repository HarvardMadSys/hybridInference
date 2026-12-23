"""User portraits against PostgreSQL: the spend-triggered sweep, end to end.

What a mock cannot show: which accounts a sweep picks (spend over the line,
from ``user_daily_cost``), the stats its SQL measures, that probes and other
days are left out, that an account without stored prompts gets stats only,
that a failed account is retried after a pause and only so often, that a
done one is not, and that the portraits leave with their account.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException

from serving.admin import user_portraits
from serving.schemas_admin import UserPortraitRunRequest
from serving.servers.routers.admin import usage_insights
from tests.fixtures import postgres
from tests.fixtures.audit import ADMIN_ACTOR

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

PREFIX = "u-portrait-"
# A day no other test writes requests for: the scan reads every account of it.
DAY = date(2001, 3, 4)


async def _cleanup(pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM api_logs WHERE request_id LIKE 'portrait-%'")
        await conn.execute("DELETE FROM user_daily_cost WHERE user_id LIKE $1", f"{PREFIX}%")
        await conn.execute("DELETE FROM users WHERE id LIKE $1", f"{PREFIX}%")
        await conn.execute("DELETE FROM user_portrait_runs WHERE day = $1", DAY)
        await conn.execute(
            "DELETE FROM site_settings WHERE key = ANY($1::text[])",
            [
                usage_insights._SETTING_API_KEY,
                user_portraits.SETTING_MODEL,
                user_portraits.SETTING_ENABLED,
                user_portraits.SETTING_MAX_USERS,
            ],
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
    error: str | None = None,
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
            "request_payload, prompt, error) "
            "VALUES ($1, $2, 'glm-5.1', 'zhipu', $3, $4, 100, 10, 0.01, 's1', $5::jsonb, "
            "$6::jsonb, $7, $8)",
            f"portrait-{_seq}",
            at,
            user_id,
            status,
            json.dumps(metadata),
            json.dumps({"model": "glm-5.1"}) if text else None,
            json.dumps([{"role": "user", "content": text}]) if text else None,
            error,
        )


async def _spend(pool, user_id: str, cost: float, day: date = DAY) -> None:
    """The account's running spend for *day*, as the quota counters keep it."""
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_daily_cost (user_id, day, cost_usd, requests) VALUES ($1, $2, $3, 1) "
            "ON CONFLICT (user_id, day) DO UPDATE SET cost_usd = EXCLUDED.cost_usd",
            user_id,
            day.isoformat(),
            cost,
        )


async def _setting(pool, key: str, value: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO site_settings (key, value, value_type) VALUES ($1, $2, 'str') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            key,
            value,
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
                "labels": ["Rust", "agentic  coding", "rust"],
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


async def test_only_accounts_over_the_spend_line_are_portrayed(pool, model):
    calls, _ = model
    big = await _user(pool, "big")
    small = await _user(pool, "small")
    nocontent = await _user(pool, "nocontent")
    for hour in (1, 1, 2, 9):
        await _request(pool, big, _at(hour))
    await _request(pool, big, _at(3), status=500)
    await _request(pool, big, _at(4), probe=True, text="probe text must not be read")
    await _request(pool, small, _at(12), text="translate this")
    await _request(pool, nocontent, _at(5), text=None)
    await _spend(pool, big, 3.50)
    await _spend(pool, small, 0.99)
    await _spend(pool, nocontent, 1.00)
    # Over the line on another day only.
    await _spend(pool, small, 5.0, DAY + timedelta(days=1))

    result = await user_portraits.run_day(pool, DAY, triggered_by="admin-1")

    assert result is not None
    assert (result.users_total, result.users_done, result.users_failed) == (2, 2, 0)
    stored = await _portraits(pool)
    assert set(stored) == {big, nocontent}

    row = stored[big]
    assert row["status"] == "ok"
    assert row["portrait"] == "A developer working on a parser."
    assert row["summary"] == "- Fixed a parser\n- Ran tests"
    assert row["topics"] == ["parsers", "python"]
    assert row["labels"] == ["rust", "agentic coding"]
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
    # No request here carries tool calls.
    assert (stats["tool_requests"], stats["max_conversation_tool_calls"]) == (0, 0)
    assert stats["models"] == [{"model": "glm-5.1", "requests": 5}]
    assert stats["clients"] == [{"client": "claude-cli/2.0", "requests": 5}]

    # No stored prompts: stats only, and no model call for it.
    assert stored[nocontent]["status"] == "no_content"
    assert stored[nocontent]["portrait"] is None
    assert len(calls) == 1
    assert "probe text must not be read" not in calls[0]["content"]
    assert calls[0]["system_prompt"] == user_portraits.SYSTEM_PROMPT

    async with pool.acquire() as conn:
        run = await conn.fetchrow("SELECT * FROM user_portrait_runs WHERE day = $1", DAY)
    assert run["finished_at"] is not None
    assert (run["users_total"], run["users_done"], run["triggered_by"]) == (2, 2, "admin-1")


async def test_a_model_queued_answer_is_not_an_error_of_the_day(pool):
    """A "model queued" 503 waited for capacity and nothing ran; any other 503 failed."""
    user = await _user(pool, "queued")
    await _request(pool, user, _at(1))
    await _request(
        pool,
        user,
        _at(2),
        status=503,
        error="UpstreamModelQueued: 503, message='Service Unavailable'",
    )
    await _request(
        pool,
        user,
        _at(3),
        status=503,
        error="ClientResponseError: 503, message='Service Unavailable'",
    )

    async with pool.acquire() as conn:
        stats = await user_portraits.day_stats(conn, user, DAY)

    assert (stats["requests"], stats["errors"]) == (3, 1)


async def test_an_account_is_portrayed_once_when_it_crosses_the_line(pool, model):
    """The sweep portrays an account on the first sweep after it crosses, and never again."""
    calls, _ = model
    user = await _user(pool, "crossing")
    await _request(pool, user, _at(8))
    await _spend(pool, user, 0.40)

    assert (await user_portraits.run_day(pool, DAY)).users_total == 0
    assert calls == []

    await _spend(pool, user, 1.20)
    await user_portraits.run_day(pool, DAY)
    await _spend(pool, user, 9.00)
    await user_portraits.run_day(pool, DAY)

    assert len(calls) == 1
    assert (await _portraits(pool))[user]["status"] == "ok"


async def test_the_line_and_the_daily_cap_are_settings(pool, model):
    calls, _ = model
    users = [await _user(pool, f"cap{i}") for i in range(3)]
    for i, user in enumerate(users):
        await _request(pool, user, _at(8))
        await _spend(pool, user, 0.30 + i)
    await _setting(pool, user_portraits.SETTING_MIN_COST, "0.25")
    await _setting(pool, user_portraits.SETTING_MAX_USERS, "2")
    try:
        result = await user_portraits.run_day(pool, DAY)
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM site_settings WHERE key = $1", user_portraits.SETTING_MIN_COST
            )

    # All three are over 0.25; the cap keeps the two biggest spenders.
    assert result.users_total == 2
    assert set(await _portraits(pool)) == {users[2], users[1]}
    assert len(calls) == 2


async def test_the_daily_cap_holds_when_the_ranking_moves(pool, model):
    """An account that overtakes a portrayed one later in the day is one too many."""
    calls, fail = model
    first, flaky, late = [await _user(pool, name) for name in ("first", "flaky", "late")]
    for user, text in ((first, "a"), (flaky, "FLAKY request"), (late, "c")):
        await _request(pool, user, _at(8), text=text)
    await _spend(pool, first, 3.0)
    await _spend(pool, flaky, 2.0)
    await _setting(pool, user_portraits.SETTING_MAX_USERS, "2")
    fail.add("FLAKY")
    await user_portraits.run_day(pool, DAY)

    await _spend(pool, late, 9.0)
    fail.clear()
    # A manual run retries the failed account, which already has its place.
    result = await user_portraits.run_day(pool, DAY, triggered_by="admin-1")

    assert set(await _portraits(pool)) == {first, flaky}
    assert (result.users_total, result.users_done, result.users_failed) == (2, 2, 0)
    assert len(calls) == 3

    # A raised cap has a place for it.
    await _setting(pool, user_portraits.SETTING_MAX_USERS, "3")
    await user_portraits.run_day(pool, DAY)
    assert late in await _portraits(pool)


async def test_an_interrupted_sweep_neither_shows_as_running_nor_blocks_the_next(
    pool, model, monkeypatch
):
    from serving.servers.routers.admin import user_portraits as routes

    user = await _user(pool, "cutoff")
    await _request(pool, user, _at(8))
    await _spend(pool, user, 2.0)
    started = asyncio.Event()

    async def _hang(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    async def _run():
        return (await routes.list_user_portraits(day=DAY, _admin_id="a", pool=pool)).run

    async def _start():
        return await routes.run_user_portraits(
            UserPortraitRunRequest(),
            admin_id="admin-1",
            actor=ADMIN_ACTOR,
            pool=pool,
            op_store=AsyncMock(),
        )

    monkeypatch.setattr(user_portraits, "portray_user", _hang)
    sweep = asyncio.create_task(user_portraits.run_day(pool, DAY))
    await asyncio.wait_for(started.wait(), 10)

    assert (await _run()).finished_at is None
    with pytest.raises(HTTPException) as refused:
        await _start()
    assert refused.value.status_code == 409
    assert DAY.isoformat() in refused.value.detail

    sweep.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sweep

    monkeypatch.setattr(routes, "_run_in_background", AsyncMock())
    assert (await _start()).started
    run = await _run()
    assert run.finished_at is not None
    assert "Interrupted" in run.error


async def test_a_failed_account_is_retried_after_a_pause_and_only_so_often(pool, model):
    calls, fail = model
    good = await _user(pool, "good")
    flaky = await _user(pool, "flaky")
    await _request(pool, good, _at(8), text="write a poem")
    await _request(pool, flaky, _at(8), text="FLAKY request")
    await _spend(pool, good, 2.0)
    await _spend(pool, flaky, 2.0)
    fail.add("FLAKY")

    first = await user_portraits.run_day(pool, DAY)
    assert (first.users_done, first.users_failed) == (1, 1)
    stored = await _portraits(pool)
    assert stored[flaky]["status"] == "error"
    assert "boom" in stored[flaky]["error"]

    # Too soon: the next sweep leaves it alone.
    calls.clear()
    await user_portraits.run_day(pool, DAY)
    assert calls == []

    async def _age(attempts: int) -> None:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE user_portraits SET generated_at = NOW() - interval '1 hour', "
                "attempts = $2 WHERE user_id = $1",
                flaky,
                attempts,
            )

    # Out of attempts: the sweep gives up on it ...
    await _age(user_portraits.MAX_ATTEMPTS)
    await user_portraits.run_day(pool, DAY)
    assert calls == []

    # ... but an administrator's run still tries, and so does a sweep after a pause.
    await _age(1)
    fail.clear()
    second = await user_portraits.run_day(pool, DAY)
    assert (second.users_done, second.users_failed) == (2, 0)
    assert len(calls) == 1 and "FLAKY" in calls[0]["content"]
    assert (await _portraits(pool))[flaky]["attempts"] == 2

    calls.clear()
    await user_portraits.run_day(pool, DAY, triggered_by="admin-1", force=True)
    assert len(calls) == 2


async def test_the_earlier_portrait_is_handed_to_the_model(pool, model):
    calls, _ = model
    user = await _user(pool, "returning")
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_portraits (user_id, day, status, portrait, labels) "
            "VALUES ($1, $2, 'ok', 'Earlier: a student of chemistry.', '{student,chemistry}')",
            user,
            DAY - timedelta(days=3),
        )
    await _request(pool, user, _at(10))
    await _spend(pool, user, 1.5)

    await user_portraits.run_day(pool, DAY)

    assert "Earlier portrait: Earlier: a student of chemistry." in calls[0]["content"]
    assert "Earlier labels: student, chemistry" in calls[0]["content"]


async def test_no_key_no_run(pool, model):
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM site_settings WHERE key = $1", usage_insights._SETTING_API_KEY
        )
    with pytest.raises(user_portraits.PortraitsUnavailable):
        await user_portraits.run_day(pool, DAY)


async def test_the_sweep_covers_today_and_yesterday_and_only_when_on(pool, model):
    calls, _ = model
    late = await _user(pool, "late")
    await _request(pool, late, _at(23))
    await _spend(pool, late, 1.10)
    # Ten past midnight the next day: the account crossed at 23:55 yesterday.
    now = datetime(DAY.year, DAY.month, DAY.day, tzinfo=UTC) + timedelta(days=1, minutes=10)

    await user_portraits.scheduled_job(pool, now=now)
    assert calls == []  # off by default

    await _setting(pool, user_portraits.SETTING_ENABLED, "true")
    await user_portraits.scheduled_job(pool, now=now)
    await user_portraits.scheduled_job(pool, now=now + timedelta(minutes=10))

    assert len(calls) == 1
    assert (await _portraits(pool))[late]["status"] == "ok"


async def test_portraits_leave_with_their_account(pool, model):
    user = await _user(pool, "leaving")
    await _request(pool, user, _at(7))
    await _spend(pool, user, 2.0)
    await user_portraits.run_day(pool, DAY)
    assert user in await _portraits(pool)

    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM api_logs WHERE user_id = $1", user)
        await conn.execute("DELETE FROM user_daily_cost WHERE user_id = $1", user)
        await conn.execute("DELETE FROM users WHERE id = $1", user)

    assert user not in await _portraits(pool)


async def test_an_accounts_labels_are_its_latest_portraits(pool, model):
    """The Users list shows the labels of each account's latest portrait."""
    from serving.servers.routers.admin.user_portraits import list_user_labels

    user = await _user(pool, "labelled")
    never = await _user(pool, "neverportrayed")
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_portraits (user_id, day, status, portrait, labels) VALUES "
            "($1, $2, 'ok', 'old', '{student}'), "
            "($1, $3, 'ok', 'new', '{researcher,rust}'), "
            "($1, $4, 'error', NULL, '{}')",
            user,
            DAY - timedelta(days=2),
            DAY - timedelta(days=1),
            DAY,
        )

    response = await list_user_labels(user_ids=[user, never], _admin_id="a", pool=pool)

    assert set(response.labels) == {user}
    assert response.labels[user].labels == ["researcher", "rust"]
    assert response.labels[user].day == DAY - timedelta(days=1)
