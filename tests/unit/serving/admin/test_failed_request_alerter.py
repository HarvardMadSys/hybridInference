"""Unit tests for the failed-request Slack alerter."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from serving.observability.alerts import reset_transition_state


@pytest.fixture(autouse=True)
def _clean_transition_state():
    """The breach tracker is shared, so an open breach would leak between tests.

    A leaked open breach makes the next test look like a sustained outage
    rather than a new one, so nothing is sent — correct in production, a false
    failure here.
    """
    reset_transition_state()
    yield
    reset_transition_state()


# ── count_recent_failures SQL shape ──────────────────────────────────────


@pytest.mark.asyncio
async def test_count_recent_failures_query():
    """The failure-count SQL must filter on status_code >= 500 OR error IS NOT NULL."""
    from serving.admin.failed_request_alerter import (
        FAILED_REQUEST_COUNT_SQL,
        count_recent_failures,
    )

    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=7)

    result = await count_recent_failures(pool, window_minutes=5)

    assert result == 7
    # Verify the constant-level predicate text.
    assert "status_code >= 500" in FAILED_REQUEST_COUNT_SQL
    assert "error IS NOT NULL" in FAILED_REQUEST_COUNT_SQL
    # Gateway "model not found" (404 client errors) must be excluded so they never alert.
    assert "Model ''%'' not found" in FAILED_REQUEST_COUNT_SQL
    # Verify the call was parameterized: SQL string + bind arg, not interpolated.
    pool.fetchval.assert_awaited_once_with(FAILED_REQUEST_COUNT_SQL, 5)


def test_both_queries_exclude_gateway_model_not_found():
    """Count and breakdown queries must both exclude gateway 'model not found' rows.

    Three persisted forms exist — the completions handler message
    ``Model '<id>' not found``, the embeddings handler message
    ``Embedding model '<id>' not found``, and the rejection-log code
    ``model_not_found``. The match is anchored so an upstream provider 404
    (whose error text contains ``Not Found``) still alerts.
    """
    from serving.admin.failed_request_alerter import (
        FAILED_REQUEST_BREAKDOWN_SQL,
        FAILED_REQUEST_COUNT_SQL,
    )

    for sql in (FAILED_REQUEST_COUNT_SQL, FAILED_REQUEST_BREAKDOWN_SQL):
        # The exclusion lives on the error branch so genuine 5xx failures still count.
        assert "Model ''%'' not found" in sql
        assert "Embedding model ''%'' not found" in sql
        assert "error <> 'model_not_found'" in sql
        # Must NOT use the broad substring form that would also drop upstream
        # provider 404s (e.g. "404, message='Not Found', url=...").
        assert "ILIKE '%not found%'" not in sql


def _like(pattern: str, text: str) -> bool:
    """SQL ``LIKE`` (no ESCAPE clause) with *pattern* as written inside an SQL string literal."""
    regex = "".join(
        ".*" if char == "%" else "." if char == "_" else re.escape(char)
        for char in pattern.replace("''", "'")
    )
    return re.fullmatch(regex, text, re.DOTALL) is not None


def test_every_query_excludes_a_request_sent_to_the_wrong_completions_endpoint():
    """Chat to a completion model, or a text completion to a model no engine serves.

    Both are the caller's to change. The gateway logs both by their messages
    (``serving.protocols.text_completions``), except a Messages request's
    rejection row, which keeps the code ``not_a_chat_model``. The patterns are
    anchored at the start, so an upstream's 400 quoting either still counts.
    """
    from serving.admin.failed_request_alerter import (
        FAILED_REQUEST_BREAKDOWN_SQL,
        FAILED_REQUEST_COUNT_SQL,
        FAILED_REQUEST_RATE_SQL,
    )
    from serving.protocols.text_completions import chat_refusal, text_completion_refusal

    chat_to_completion_model = "This is not a chat model and thus not supported in the %"
    text_to_chat_model = "Model ''%'' does not support /v1/completions, %"
    for sql in (FAILED_REQUEST_COUNT_SQL, FAILED_REQUEST_BREAKDOWN_SQL, FAILED_REQUEST_RATE_SQL):
        assert f"error NOT LIKE '{chat_to_completion_model}'" in sql
        assert f"error NOT LIKE '{text_to_chat_model}'" in sql
        assert "error <> 'not_a_chat_model'" in sql

    for endpoint in ("v1/chat/completions", "v1/responses"):
        assert _like(chat_to_completion_model, chat_refusal(endpoint))
    assert _like(text_to_chat_model, text_completion_refusal("org/base-7b"))
    upstream = f"ClientResponseError: 400, message={chat_refusal()!r}"
    assert not _like(chat_to_completion_model, upstream)


def test_both_queries_exclude_rate_limit_rejections_by_status():
    """429 rate-limit rejections must never page Slack, whatever the error code.

    Excluded by *status*, not by enumerating error strings: the gateway's own
    ``quota_exceeded`` / ``concurrency_limit_exceeded`` rejections are only two
    of the sources. Edge/proxy layers in front of the gateway persist 429 rows
    with their own codes (e.g. ``ip_blocked`` from IP-level rate limiting), and
    a string allowlist silently re-admits every code nobody thought to list.
    Genuine 5xx still counts via ``status_code >= 500``.
    """
    from serving.admin.failed_request_alerter import (
        FAILED_REQUEST_BREAKDOWN_SQL,
        FAILED_REQUEST_COUNT_SQL,
    )

    for sql in (FAILED_REQUEST_COUNT_SQL, FAILED_REQUEST_BREAKDOWN_SQL):
        # IS DISTINCT FROM (not <>) keeps NULL-status error rows counting.
        assert "status_code IS DISTINCT FROM 429" in sql
        # The brittle per-code form must not come back.
        assert "error <> 'quota_exceeded'" not in sql
        assert "error <> 'concurrency_limit_exceeded'" not in sql


def test_both_queries_exclude_client_disconnects():
    """Client disconnects (status 499) must never page Slack.

    ``completions_stream._finalize_cancelled`` logs a dropped streaming
    connection as status 499 ("client closed request") with a non-null
    ``error`` ("Client disconnected before the stream completed"). That is
    client behavior, not a service fault, so both predicates must exclude it on
    the error branch. The guard is status-based (499 is assigned nowhere else)
    so it survives any rewording of the error text, and uses ``IS DISTINCT
    FROM`` so NULL-status error rows keep counting. Genuine 5xx still counts via
    ``status_code >= 500``; gateway timeouts (504) are intentionally not excluded.
    """
    from serving.admin.failed_request_alerter import (
        FAILED_REQUEST_BREAKDOWN_SQL,
        FAILED_REQUEST_COUNT_SQL,
    )

    for sql in (FAILED_REQUEST_COUNT_SQL, FAILED_REQUEST_BREAKDOWN_SQL):
        assert "status_code IS DISTINCT FROM 499" in sql


@pytest.mark.asyncio
async def test_count_recent_failures_rejects_nonpositive_window():
    """window_minutes <= 0 must raise ValueError before touching the pool."""
    from serving.admin.failed_request_alerter import count_recent_failures

    pool = MagicMock()
    pool.fetchval = AsyncMock()

    with pytest.raises(ValueError, match="window_minutes must be > 0"):
        await count_recent_failures(pool, window_minutes=0)

    pool.fetchval.assert_not_awaited()


@pytest.mark.asyncio
async def test_count_recent_failures_handles_null():
    """fetchval returning None must be coerced to 0, not blow up."""
    from serving.admin.failed_request_alerter import count_recent_failures

    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=None)

    assert await count_recent_failures(pool, window_minutes=5) == 0


# ── Alerter behavior ─────────────────────────────────────────────────────


def _make_alerter(pool, *, threshold=20, window=5, cooldown=5, now_fn=None):
    from serving.admin.failed_request_alerter import FailedRequestAlerter

    return FailedRequestAlerter(
        pool=pool,
        threshold=threshold,
        window_minutes=window,
        cooldown_minutes=cooldown,
        now_fn=now_fn or (lambda: datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)),
    )


@pytest.mark.asyncio
async def test_alerter_fires_over_threshold():
    """count == 21 (one over threshold of 20) must call alert_slack with expected context."""
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=21)
    pool.fetchrow = AsyncMock(return_value=None)
    alerter = _make_alerter(pool, threshold=20, window=5)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_alert:
        await alerter.run_check()

    mock_alert.assert_awaited_once()
    args, kwargs = mock_alert.await_args
    severity, title, context = args
    assert severity.value == "error"
    assert "Failed-request rate exceeded" in title
    assert context["count"] == 21
    assert context["window_minutes"] == 5
    assert context["threshold"] == 20
    assert kwargs["dedupe_key"] == "failed_request_rate_db"


@pytest.mark.asyncio
async def test_alerter_breakdown_failure_does_not_block_alert():
    """If the breakdown query raises, the alert still fires with just count/window/threshold."""
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=25)
    pool.fetchrow = AsyncMock(side_effect=RuntimeError("db hiccup"))
    alerter = _make_alerter(pool, threshold=20, window=5)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_alert:
        await alerter.run_check()

    mock_alert.assert_awaited_once()
    args, _ = mock_alert.await_args
    _, _, context = args
    assert context["count"] == 25
    assert "status_codes" not in context


@pytest.mark.parametrize(
    ("error", "named"),
    [
        # format_exception_for_db: the class, then the upstream's own words.
        (
            "ClientResponseError: 400, message='Bad Request' | upstream_body="
            '{"error": "invalid tool arguments: {\\"ssn\\": \\"078-05-1120\\"}"}',
            "ClientResponseError",
        ),
        ("TimeoutError", "TimeoutError"),
        # A rejection-log code stands alone.
        ("quota_exceeded", "quota_exceeded"),
        # A handler's own sentence names no type.
        ("invalid embedding response: 1 validation error for input 'my secret'", "unclassified"),
    ],
)
def test_the_sample_names_the_error_type_and_never_quotes_it(error, named):
    from serving.admin.failed_request_alerter import error_type_of

    assert error_type_of(error) == named


@pytest.mark.asyncio
async def test_an_upstream_error_quoting_the_request_never_reaches_the_channel(monkeypatch):
    """The card carries the failure's class and status; the text stays in api_logs."""
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.test/abc")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=25)
    pool.fetchrow = AsyncMock(
        return_value={
            "status_codes": "400",
            "providers": "openai",
            "models": "gpt-4o",
            "sample_error": (
                "ClientResponseError: 400, message='Bad Request' | upstream_body="
                "please summarise my diagnosis: patient Jane Roe, HIV positive"
            ),
            "sample_status": 400,
        }
    )
    alerter = _make_alerter(pool, threshold=20)
    fake_client = AsyncMock()
    fake_client.post = AsyncMock(return_value=MagicMock(status_code=200, text="ok"))

    class _ClientCtx:
        async def __aenter__(self_inner):
            return fake_client

        async def __aexit__(self_inner, *_a):
            return False

    with patch("serving.observability.alerts.httpx.AsyncClient", return_value=_ClientCtx()):
        await alerter.run_check()

    body = fake_client.post.await_args.kwargs["json"]["text"]
    assert "ClientResponseError" in body
    assert "Jane Roe" not in body
    assert "diagnosis" not in body
    assert "Bad Request" not in body


# ── register_alerter_job ─────────────────────────────────────────────────


def test_register_adds_the_job():
    """Registration adds one APScheduler interval job, whatever the configuration."""
    from serving.admin import failed_request_alerter

    fake_scheduler = MagicMock()
    pool = MagicMock()

    with patch.object(
        failed_request_alerter,
        "get_scheduler",
        return_value=fake_scheduler,
    ):
        failed_request_alerter.register_alerter_job(pool)

    fake_scheduler.add_job.assert_called_once()
    _args, kwargs = fake_scheduler.add_job.call_args
    assert kwargs["id"] == "failed_request_alerter"
    assert kwargs["replace_existing"] is True
    assert kwargs["max_instances"] == 1


def test_register_no_scheduler_is_safe():
    """If get_scheduler returns None, registration logs and bails — no crash."""
    from serving.admin import failed_request_alerter

    pool = MagicMock()

    with patch.object(failed_request_alerter, "get_scheduler", return_value=None):
        # Must not raise.
        failed_request_alerter.register_alerter_job(pool)


@pytest.mark.asyncio
async def test_alerter_swallows_query_exception():
    """If the failure-count query raises, run_check logs and returns — no crash."""
    pool = MagicMock()
    pool.fetchval = AsyncMock(side_effect=RuntimeError("db down"))
    pool.fetchrow = AsyncMock(return_value=None)
    alerter = _make_alerter(pool)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_alert:
        await alerter.run_check()  # must not raise

    mock_alert.assert_not_awaited()


# ── Rate rule ────────────────────────────────────────────────────────────


def _rate_alerter(pool, *, threshold=200, rate=0.02, min_count=10):
    from serving.admin.failed_request_alerter import FailedRequestAlerter

    return FailedRequestAlerter(
        pool=pool,
        threshold=threshold,
        window_minutes=5,
        cooldown_minutes=5,
        now_fn=lambda: datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC),
        rate_threshold=rate,
        rate_min_count=min_count,
    )


def _rate_pool(failures: int, total: int):
    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value={"failures": failures, "total": total})
    pool.fetch = AsyncMock(return_value=[])
    return pool


@pytest.mark.asyncio
async def test_rate_rule_fires_far_below_the_absolute_threshold():
    """The #1361 shape: ~1% of traffic failing, ~87x below the absolute bar.

    24 failures in a 5-minute window is nowhere near threshold=200, which is why
    a defect running at that rate went unalerted for 18 days.
    """
    pool = _rate_pool(failures=24, total=1000)
    alerter = _rate_alerter(pool)
    with patch(
        "serving.admin.failed_request_alerter.alert_on_transition",
        new=AsyncMock(return_value=True),
    ) as sink:
        await alerter.run_check()
    kwargs = sink.await_args.kwargs
    assert kwargs["breached"] is True
    ctx = kwargs["context"]()
    assert ctx["trigger"] == "rate"
    assert ctx["failure_rate"] == 0.024
    assert ctx["count"] == 24


def test_both_queries_exclude_model_queued_answers():
    """An on-demand model's "model queued" 503s must never page Slack.

    While the model's cluster job waits for a node every request is answered
    that way, possibly for hours. The rows are matched by the class name
    ``format_exception_for_db`` prefixes, so any other 503 still counts, and a
    NULL ``error`` keeps counting (``NOT LIKE`` alone would drop it).
    """
    from serving.admin.failed_request_alerter import (
        FAILED_REQUEST_BREAKDOWN_SQL,
        FAILED_REQUEST_COUNT_SQL,
        FAILED_REQUEST_RATE_SQL,
    )

    for sql in (FAILED_REQUEST_COUNT_SQL, FAILED_REQUEST_BREAKDOWN_SQL, FAILED_REQUEST_RATE_SQL):
        assert "(error IS NULL OR (error NOT LIKE 'UpstreamModelQueued:%'" in sql


def test_every_query_reads_direct_requests_only():
    """A batch item's attempts must never page, nor count toward the total.

    The batch worker retries a failed attempt and reports the item's outcome in
    the batch; one batch on a slow on-demand model otherwise sets the window's
    failure rate on a quiet gateway. The total excludes them too, so a batch's
    successes cannot dilute a real failure rate among direct requests.
    """
    from serving.admin.failed_request_alerter import (
        FAILED_REQUEST_BREAKDOWN_SQL,
        FAILED_REQUEST_COUNT_SQL,
        FAILED_REQUEST_RATE_SQL,
    )

    for sql in (FAILED_REQUEST_COUNT_SQL, FAILED_REQUEST_BREAKDOWN_SQL, FAILED_REQUEST_RATE_SQL):
        where = sql[sql.index("WHERE timestamp") :]
        assert "batch_job_id IS NULL" in where
