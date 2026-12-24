"""The DB failed-request alerter's breakdown, against PostgreSQL.

The sample it posts to Slack or WeCom is the newest failure's type and status,
both read from the same row, and never the error text, which an upstream can
fill with the caller's own request.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from routing.routers import ProviderPinError, UnsupportedInputModalityError
from serving.admin.failed_request_alerter import (
    count_recent_failures,
    count_recent_failures_and_total,
    fetch_failure_breakdown,
)
from serving.protocols.text_completions import (
    NOT_A_CHAT_MODEL,
    chat_refusal,
    text_completion_refusal,
)
from serving.utils.errors import format_exception_for_db
from tests.fixtures import postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]


@pytest_asyncio.fixture
async def pool():
    pool = await postgres.create_pool(min_size=1, max_size=10)
    try:
        await pool.execute("TRUNCATE TABLE api_logs")
        yield pool
    finally:
        try:
            await pool.execute("TRUNCATE TABLE api_logs")
        finally:
            await pool.close()


async def _insert(
    pool,
    request_id: str,
    *,
    at: datetime,
    status: int,
    error: str | None,
    batch_job_id: str | None = None,
) -> None:
    async with pool.acquire() as connection:
        await connection.execute(
            """
            INSERT INTO api_logs
                (request_id, model_id, provider, timestamp, status_code, error, batch_job_id)
            VALUES ($1, 'gpt-4o', 'openai', $2, $3, $4, $5)
            """,
            request_id,
            at,
            status,
            error,
            batch_job_id,
        )


async def test_the_sample_is_the_newest_failures_type_and_status_without_its_text(pool):
    now = datetime.now(UTC)
    await _insert(pool, "older", at=now - timedelta(minutes=2), status=500, error="KeyError: 'x'")
    # Two failures in the same instant: the later row is the sample, for both fields.
    tied = now - timedelta(seconds=30)
    await _insert(
        pool,
        "tied-first",
        at=tied,
        status=502,
        error="ServerDisconnectedError: upstream went away",
    )
    await _insert(
        pool,
        "tied-second",
        at=tied,
        status=400,
        error=(
            "ClientResponseError: 400, message='Bad Request' | upstream_body="
            "please summarise my diagnosis: patient Jane Roe"
        ),
    )
    await _insert(pool, "ok", at=now, status=200, error=None)

    breakdown = await fetch_failure_breakdown(pool, 5)

    assert breakdown["status_codes"] == "400, 500, 502"
    assert breakdown["sample_error_type"] == "ClientResponseError"
    assert breakdown["sample_status"] == 400
    assert "sample_error" not in breakdown
    assert "Jane Roe" not in repr(breakdown)


async def test_batch_attempts_count_neither_as_failures_nor_in_the_total(pool):
    now = datetime.now(UTC)
    for i in range(5):
        await _insert(
            pool,
            f"batch-{i}",
            at=now - timedelta(seconds=10 + i),
            status=504,
            error="UpstreamRequestTimedOut: no answer in 570 s",
            batch_job_id="batch_abc",
        )
    await _insert(pool, "batch-ok", at=now, status=200, error=None, batch_job_id="batch_abc")
    await _insert(pool, "direct-fail", at=now, status=500, error="KeyError: 'x'")
    await _insert(pool, "direct-ok", at=now, status=200, error=None)

    assert await count_recent_failures(pool, 5) == 1
    assert await count_recent_failures_and_total(pool, 5) == (1, 2)
    breakdown = await fetch_failure_breakdown(pool, 5)
    assert breakdown["status_codes"] == "500"
    assert breakdown["sample_error_type"] == "KeyError"


async def test_the_gateways_own_refusals_are_no_failures(pool):
    """A pin or media no route can serve is the caller's to change, in either chat mode."""
    now = datetime.now(UTC)
    refusals = [
        ProviderPinError("Requested provider 'nope' is not available for model 'gpt-4o'"),
        UnsupportedInputModalityError("No route accepts image", model_id="m", modalities={"image"}),
    ]
    for i, refusal in enumerate(refusals):
        await _insert(
            pool, f"refused-{i}", at=now, status=400, error=format_exception_for_db(refusal)
        )
    await _insert(pool, "upstream-400", at=now, status=400, error="ClientResponseError: 400")
    await _insert(pool, "no-text", at=now, status=500, error=None)

    assert await count_recent_failures_and_total(pool, 5) == (2, 4)
    assert (await fetch_failure_breakdown(pool, 5))["sample_error_type"] == "ClientResponseError"


async def test_a_request_sent_to_the_wrong_completions_endpoint_is_no_failure(pool):
    """Chat to a completion model, or a text completion to a model no engine serves.

    Chat completions and Responses log the refusal's message, a Messages
    request's rejection row its code.
    """
    now = datetime.now(UTC)
    endpoints = ("v1/chat/completions", "v1/responses")
    refusals = [
        *(chat_refusal(endpoint) for endpoint in endpoints),
        NOT_A_CHAT_MODEL,
        text_completion_refusal("m"),
    ]
    for i, refusal in enumerate(refusals):
        await _insert(pool, f"refused-{i}", at=now, status=400, error=refusal)
    # An upstream's 400 still counts, even one quoting the gateway's message.
    await _insert(
        pool,
        "upstream-400",
        at=now,
        status=400,
        error=f"ClientResponseError: 400, message={chat_refusal()!r}",
    )

    assert await count_recent_failures(pool, 5) == 1
    assert await count_recent_failures_and_total(pool, 5) == (1, 5)
    breakdown = await fetch_failure_breakdown(pool, 5)
    assert breakdown["status_codes"] == "400"
    assert breakdown["sample_error_type"] == "ClientResponseError"
