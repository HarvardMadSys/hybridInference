"""Unit tests for per-provider model activity aggregation."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

from tests.fixtures.api_log_capture import _store_with_capture


def _activity_row(provider: str, *, model_id: str = "glm-5.2") -> dict:
    ts = datetime(2026, 6, 30, 8, 0, tzinfo=UTC)
    return {
        "model_id": model_id,
        "provider": provider,
        "request_count": 3,
        "success_count": 2,
        "last_request_at": ts,
        "avg_latency_ms": 123.4,
        "stream_count": 1,
        "non_stream_count": 2,
        "stream_success_count": 1,
        "non_stream_success_count": 1,
        "stream_last_success_at": ts,
        "non_stream_last_success_at": ts,
        "stream_avg_ttft_ms": 45.6,
        "avg_completion_tokens": 78.9,
        "stream_avg_completion_tokens": 80.1,
        "non_stream_avg_completion_tokens": 77.7,
    }


async def test_get_model_activity_excludes_synthetic_provider_labels():
    store, conn = _store_with_capture()
    conn.fetch = AsyncMock(
        return_value=[_activity_row("router"), _activity_row(""), _activity_row("zai")]
    )

    result = await store.get_model_activity(window_minutes=15)

    assert set(result) == {"glm-5.2::zai"}
    sql = conn.fetch.await_args.args[0]
    assert "provider NOT IN ('', 'router')" in sql
    assert "(metadata->>'synthetic_probe') IS DISTINCT FROM 'true'" in sql
