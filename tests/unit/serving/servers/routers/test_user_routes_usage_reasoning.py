"""/user/usage says "unknown" for reasoning no request reported, never 0."""

from unittest.mock import AsyncMock

import pytest

from serving.servers.routers import user_routes

pytestmark = pytest.mark.asyncio


async def test_a_user_without_a_key_reports_reasoning_as_unknown(monkeypatch):
    op_store = AsyncMock()
    op_store.get_active_key_by_account.return_value = None

    async def _cap(role, rt, *, is_admin=False):
        return 1

    monkeypatch.setattr(user_routes, "get_user_concurrency_for_role", _cap)
    monkeypatch.setattr(user_routes, "get_runtime_settings_instance", lambda: None)
    resp = await user_routes.get_usage(
        period="today",
        current_user={"user_id": "u1", "role": "free"},
        op_store=op_store,
        log_store=None,
    )

    assert resp.usage.reasoning_tokens is None
    assert resp.usage.reasoning_tokens_known_requests == 0
