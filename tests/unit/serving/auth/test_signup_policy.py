"""Unit tests for the signup domain allowlist policy.

These exercise ``serving.auth.signup_policy`` against a fake operational
store. The store matches a domain against the allowlist in PostgreSQL;
``is_domain_allowed`` hands the email to it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from serving.auth.signup_policy import (
    allowlist_is_empty,
    invalidate_allowlist_cache,
    is_domain_allowed,
)


class _FakeStore:
    """Minimal in-memory store implementing the allowlist contract."""

    def __init__(self, rows: list[tuple[str, bool]] | None = None) -> None:
        # Stored in normalized form: lowercase, no leading "*.".
        self.rows: set[tuple[str, bool]] = set(rows or [])
        self.is_empty_calls = 0

    async def signup_allowlist_is_empty(self) -> bool:
        self.is_empty_calls += 1
        return not self.rows


@pytest.fixture(autouse=True)
def _clear_cache():
    """Reset the in-process allowlist-empty cache between tests."""
    invalidate_allowlist_cache()
    yield
    invalidate_allowlist_cache()


# ---------------------------------------------------------------------------
# is_domain_allowed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_store_decides_whether_a_domain_is_allowed():
    store = AsyncMock()
    for answer in (True, False):
        store.is_signup_domain_allowed.return_value = answer
        assert await is_domain_allowed("alice@acme.com", store) is answer
    store.is_signup_domain_allowed.assert_awaited_with("alice@acme.com")


# ---------------------------------------------------------------------------
# allowlist_is_empty (TTL cache behavior)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_allowlist_is_empty_caches_within_ttl():
    """Repeated calls within TTL don't hit the store again."""
    store = _FakeStore([])
    first = await allowlist_is_empty(store)
    second = await allowlist_is_empty(store)
    assert first is True
    assert second is True
    assert store.is_empty_calls == 1


@pytest.mark.asyncio
async def test_invalidate_drops_cache():
    """invalidate_allowlist_cache forces a refresh on the next call."""
    store = _FakeStore([])
    await allowlist_is_empty(store)
    invalidate_allowlist_cache()
    await allowlist_is_empty(store)
    assert store.is_empty_calls == 2


@pytest.mark.asyncio
async def test_allowlist_is_empty_reflects_population():
    """After invalidation, a populated store reports not-empty."""
    store = _FakeStore([("acme.com", False)])
    invalidate_allowlist_cache()
    assert await allowlist_is_empty(store) is False


@pytest.mark.asyncio
async def test_repeated_admin_edits_bound_reads_without_returning_stale_empty(monkeypatch):
    """Churn cannot monopolize the lock or turn an invalidated True into approval."""
    store = _FakeStore([])

    async def read_during_edits():
        store.is_empty_calls += 1
        if store.is_empty_calls <= 3:
            # An edit completes after each of the first three empty snapshots.
            invalidate_allowlist_cache()
        return True

    monkeypatch.setattr(store, "signup_allowlist_is_empty", read_during_edits)
    assert await allowlist_is_empty(store) is False
    assert store.is_empty_calls == 3
    # The conservative answer was not cached, and the lock was released.
    assert await allowlist_is_empty(store) is True
    assert await allowlist_is_empty(store) is True
    assert store.is_empty_calls == 4
