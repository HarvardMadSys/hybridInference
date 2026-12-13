"""Tests for the served-model / served-endpoint columns on api_logs inserts."""

from __future__ import annotations

import pytest

from tests.fixtures.api_log_capture import (
    _log,
    _store_with_capture,
)

SERVED_ENDPOINT_ARG = 35


@pytest.mark.asyncio
async def test_served_endpoint_falls_back_to_base_url_then_provider():
    store, conn = _store_with_capture()
    # No endpoint_id -> base_url
    await _log(store, metadata={"base_url": "https://api.example.test"})
    args = conn.execute.await_args.args
    assert args[SERVED_ENDPOINT_ARG] == "https://api.example.test"

    # No endpoint_id, no base_url -> provider
    store2, conn2 = _store_with_capture()
    await _log(store2, provider="minimax", metadata={})
    args2 = conn2.execute.await_args.args
    assert args2[SERVED_ENDPOINT_ARG] == "minimax"
