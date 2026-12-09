"""An API key's auth context for ``verify_api_key``: a row, a store that returns it.

``_verify`` and ``_refusal`` reach the key's limits only with user auth on: set
``USER_AUTH_ENABLED=1`` and an ``API_KEY_SECRET``, and clear ``RAG_API_KEY``, as the
``_auth_on`` fixture of each module that uses them does. With user auth off,
``verify_api_key`` lets the request through as anonymous and no limit runs; without
``API_KEY_SECRET`` the key cannot be hashed.

They lived in ``tests/unit/serving/servers/test_auth_key_limits.py``, which
other test modules imported. Imported from a test module, the helpers loaded a
second copy of it; from here there is one.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, Request

from serving.servers.auth import verify_api_key
from serving.storage.base import OperationalStore
from tests.fixtures.on_behalf import on_behalf_request

KEY = "hyi-limited-key"


def _row(**overrides) -> dict:
    """An auth-context row as ``get_auth_context_with_spend`` returns it."""
    row = {
        "id": 21,
        "user_id": "owner-1",
        "user_name": "Owner",
        "quota_daily_cost_usd": 100.0,
        "role": "free",
        "email": "owner@example.com",
        "email_verified": True,
        "preferences": {},
        "max_concurrent_requests": None,
        "key_prefix": "hyi-limited1",
        "key_name": "ci",
        "budget_daily_usd": None,
        "budget_monthly_usd": None,
        "allowed_models": None,
        "key_spent_today_usd": 0,
        "key_spent_month_usd": 0,
        "cost_usd": 0.0,
    }
    row.update(overrides)
    return row


def _store(row: dict | None) -> MagicMock:
    """A spec'd store, so the merged single-round-trip lookup is the one used."""
    store = MagicMock(spec=OperationalStore)
    store.get_auth_context_with_spend = AsyncMock(return_value=row)
    store.get_auth_context_by_key_hash = AsyncMock(return_value=row)
    store.get_auth_context_lightweight = AsyncMock(return_value=row)
    store.get_user_cost_today = AsyncMock(return_value=0.0)
    store.get_key_spend = AsyncMock(return_value=(0.0, 0.0))
    store.update_key_last_used = AsyncMock()
    # An account no live key answers for has recorded no quota: it never held a key.
    store.get_account_quota = AsyncMock(return_value=None)
    return store


async def _verify(store, *, x_on_behalf_of: str | None = None) -> dict:
    # Every header explicitly: the dependency's defaults are ``Header`` markers.
    # A request made on someone's behalf is the docs assistant's, with the
    # gateway's own assertion for it (tests/fixtures/on_behalf.py).
    return await verify_api_key(
        request=on_behalf_request(x_on_behalf_of) if x_on_behalf_of else MagicMock(spec=Request),
        authorization=f"Bearer {KEY}",
        x_api_key=None,
        x_on_behalf_of=x_on_behalf_of,
        op_store=store,
    )


async def _refusal(store) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        await _verify(store)
    await asyncio.sleep(0)  # let the fire-and-forget rejection log run
    assert caught.value.status_code == 429
    return caught.value
