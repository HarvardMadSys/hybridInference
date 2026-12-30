"""The admin analytics summary against real PostgreSQL, over rows whose answer is known."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from serving.servers.routers.admin import analytics
from tests.fixtures import postgres

if TYPE_CHECKING:
    import asyncpg

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def pool():
    """An empty ``api_logs`` and two accounts: one with an email, one with a login name."""
    pool = await postgres.create_pool(min_size=1, max_size=2)

    async def clean() -> None:
        await pool.execute("TRUNCATE api_logs")
        await pool.execute("DELETE FROM users WHERE id LIKE 'analytics-%'")

    await clean()
    await pool.execute(
        "INSERT INTO users (id, email, login_name, user_name) VALUES "
        "('analytics-email', 'ada@example.test', 'ada', 'Ada'), "
        "('analytics-login', NULL, 'service', 'Service')"
    )
    try:
        yield pool
    finally:
        await clean()
        await pool.close()


async def _log(
    pool: asyncpg.Pool,
    count: int,
    model: str,
    provider: str,
    user: str | None,
    *,
    tokens: tuple[int | None, int | None, int | None] = (None, None, None),
    turns: tuple[int | None, int | None] = (None, None),
    age: timedelta = timedelta(minutes=30),
) -> None:
    """Log *count* equal requests; *tokens* are prompt, cache read and completion."""
    await pool.execute(
        "INSERT INTO api_logs (request_id, model_id, provider, user_id, prompt_tokens, "
        "cache_read_tokens, completion_tokens, num_turns, num_user_turns, timestamp) "
        "SELECT gen_random_uuid()::text, $2, $3, $4, $5, $6, $7, $8, $9, $10 "
        "FROM generate_series(1, $1)",
        count,
        model,
        provider,
        user,
        *tokens,
        *turns,
        datetime.now(UTC) - age,
    )


def _shares(entries) -> list[tuple[str, int, float]]:
    return [(entry.name, entry.requests, entry.fraction) for entry in entries]


async def test_the_summary_of_known_requests(pool) -> None:
    ada, service, deleted = "analytics-email", "analytics-login", "analytics-deleted"
    await _log(pool, 3, "m-a", "p-1", ada, tokens=(100, 40, 10), turns=(4, 2))
    # The same user and model through another provider, with no token counts.
    await _log(pool, 1, "m-a", "p-2", ada, turns=(1, 1))
    await _log(pool, 2, "m-a", "p-2", service, tokens=(7, None, 1))
    await _log(pool, 2, "m-a", "p-2", deleted, tokens=(50, 0, 5))
    await _log(pool, 6, "m-b", "p-3", service, tokens=(None, None, 2))
    # Requests of no account count in the breakdowns and averages only.
    await _log(pool, 5, "m-c", "p-4", None, tokens=(9, 9, 9), turns=(10, None))
    for number, model in enumerate(("m-d", "m-e", "m-f", "m-g")):
        await _log(pool, 1, model, f"p-{5 + number % 2}", None)
    await _log(pool, 50, "m-old", "p-1", ada, turns=(99, 99), age=timedelta(days=2))

    summary = await analytics._load_analytics(pool, "day")

    assert summary.active_users == 3
    assert summary.avg_turns == pytest.approx((3 * 4 + 1 + 5 * 10) / 9)
    assert summary.avg_user_turns == pytest.approx((3 * 2 + 1) / 4)
    # The label is the email, else the login name, else the id.
    assert [(u.user_id, u.email, u.requests, u.fraction) for u in summary.top_users] == [
        (service, "service", 8, 8 / 14),
        (ada, "ada@example.test", 4, 4 / 14),
        (deleted, deleted, 2, 2 / 14),
    ]
    # Equal counts are ordered by name; the rest are summed, and sorted by the sum.
    assert _shares(summary.by_model) == [
        ("m-a", 8, 8 / 23),
        ("m-b", 6, 6 / 23),
        ("m-c", 5, 5 / 23),
        ("others", 2, 2 / 23),
        ("m-d", 1, 1 / 23),
        ("m-e", 1, 1 / 23),
    ]
    assert _shares(summary.by_provider) == [
        ("p-3", 6, 6 / 23),
        ("p-2", 5, 5 / 23),
        ("p-4", 5, 5 / 23),
        ("others", 4, 4 / 23),
        ("p-1", 3, 3 / 23),
    ]
    assert [entry.model_dump() for entry in summary.by_model_top_users] == [
        {
            "model": "m-a",
            "requests": 8,
            "tokens": 456,
            "prompt_tokens": 414,
            "cache_read_tokens": 120,
            "completion_tokens": 42,
            "users": [
                _user(ada, "ada@example.test", 4, prompt=300, cached=120, completion=30),
                _user(deleted, deleted, 2, prompt=100, cached=0, completion=10),
                _user(service, "service", 2, prompt=14, cached=0, completion=2),
            ],
        },
        {
            "model": "m-b",
            "requests": 6,
            "tokens": 12,
            "prompt_tokens": 0,
            "cache_read_tokens": 0,
            "completion_tokens": 12,
            "users": [_user(service, "service", 6, prompt=0, cached=0, completion=12)],
        },
    ]
    assert sum(bucket.request_count for bucket in summary.sparkline) == 23


def _user(user_id: str, email: str, requests: int, *, prompt: int, cached: int, completion: int):
    return {
        "email": email,
        "user_id": user_id,
        "requests": requests,
        "tokens": prompt + completion,
        "prompt_tokens": prompt,
        "cache_read_tokens": cached,
        "completion_tokens": completion,
    }


async def test_the_model_list_keeps_the_same_models_when_counts_are_equal(pool) -> None:
    models = [f"m-{number:02d}" for number in range(analytics._TOP_USERS_MODEL_LIMIT + 5)]
    for model in reversed(models):
        await _log(pool, 1, model, "p", "analytics-email")

    summary = await analytics._load_analytics(pool, "day")

    assert [entry.model for entry in summary.by_model_top_users] == models[
        : analytics._TOP_USERS_MODEL_LIMIT
    ]


async def test_the_summary_of_no_requests_is_empty(pool) -> None:
    summary = await analytics._load_analytics(pool, "day")

    assert (summary.active_users, summary.avg_turns, summary.avg_user_turns) == (0, None, None)
    assert summary.top_users == []
    assert summary.by_model == []
    assert summary.by_provider == []
    assert summary.by_model_top_users == []
