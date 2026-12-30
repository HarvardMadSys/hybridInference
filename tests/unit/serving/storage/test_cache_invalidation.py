"""Tests for cache invalidation correctness under the auth hot path.

Verifies that a user's status change or another account change invalidates
what is cached about the account at once, within the 30s TTL window.
``test_cache_per_account_invalidation.py`` covers which entries each write evicts.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.storage.cache import CachedOperationalStore
from serving.storage.cache_backend import InMemoryCache


@pytest.fixture
def cache() -> InMemoryCache:
    return InMemoryCache()


@pytest.fixture
def inner() -> MagicMock:
    store = MagicMock()
    store.get_auth_context_by_key_hash = AsyncMock()
    store.get_auth_context_lightweight = AsyncMock()
    store.get_user_by_id = AsyncMock()
    store.get_user_preferences = AsyncMock(return_value={})
    store.update_user_fields = AsyncMock()
    return store


@pytest.fixture
def cached(inner, cache) -> CachedOperationalStore:
    return CachedOperationalStore(inner, cache)


class TestUserStatusChangeInvalidation:
    """A status or role change must invalidate cached auth data."""

    async def test_status_change_also_clears_auth_cache(self, cached, inner):
        """Changing status must bust the auth cache, not just the user cache.

        A key cached before the status change would otherwise continue to
        authenticate the suspended user until the TTL expires.
        """
        key_hash = "key-for-suspended-user"
        inner.get_auth_context_by_key_hash.return_value = {
            "user_id": "u1",
            "status": "active",
        }
        # Warm the auth cache
        await cached.get_auth_context_by_key_hash(key_hash)
        assert inner.get_auth_context_by_key_hash.await_count == 1

        # Suspend the user — must purge the auth cache
        inner.get_auth_context_by_key_hash.return_value = None
        await cached.update_user_fields("u1", status="suspended")

        # Next auth lookup must hit the inner store, not the now-stale cache
        await cached.get_auth_context_by_key_hash(key_hash)
        assert inner.get_auth_context_by_key_hash.await_count == 2, (
            "auth cache was not invalidated after status change"
        )

    async def test_non_auth_field_change_does_not_clear_auth_cache(self, cached, inner):
        """Updating a field like preferences must NOT flush the auth cache."""
        key_hash = "key-for-pref-update"
        inner.get_auth_context_by_key_hash.return_value = {"user_id": "u3"}
        await cached.get_auth_context_by_key_hash(key_hash)
        assert inner.get_auth_context_by_key_hash.await_count == 1

        await cached.update_user_fields("u3", preferences={"theme": "dark"})

        # Auth cache should still be warm — no extra inner call
        await cached.get_auth_context_by_key_hash(key_hash)
        assert inner.get_auth_context_by_key_hash.await_count == 1, (
            "auth cache was unexpectedly flushed for a non-auth field update"
        )


class TestAccountChangesInvalidation:
    """Every account change that reaches the store clears what was cached about it.

    These wrappers had no test of their own: the routes that call them mock the
    whole store, so a wrapper that raised after the database changed (as
    ``bind_user_email`` once did) went unnoticed.
    """

    @staticmethod
    async def _prime(cached, inner) -> None:
        inner.get_user_by_id.return_value = {"id": "u1", "status": "active"}
        inner.get_auth_context_by_key_hash.return_value = {"user_id": "u1"}
        inner.get_auth_context_lightweight.return_value = {"user_id": "u1"}
        await cached.get_user_by_id("u1")
        await cached.get_auth_context_by_key_hash("h1")
        await cached.get_auth_context_lightweight("h1")
        inner.get_user_by_id.return_value = {"id": "u1", "status": "changed"}
        inner.get_auth_context_by_key_hash.return_value = None
        inner.get_auth_context_lightweight.return_value = None

    @pytest.mark.parametrize(
        ("method", "returns", "call"),
        [
            ("bind_user_email", True, lambda c: c.bind_user_email("u1", "new@example.com")),
            ("bind_user_phone", True, lambda c: c.bind_user_phone("u1", "+15550100")),
            ("begin_hard_delete_user", "claim", lambda c: c.begin_hard_delete_user("u1")),
            (
                "release_hard_delete_user_claim",
                None,
                lambda c: c.release_hard_delete_user_claim("u1", "claim"),
            ),
            (
                "resume_user",
                None,
                lambda c: c.resume_user("u1", admin_id="a1"),
            ),
            (
                "hard_delete_user",
                {"users": 1},
                lambda c: c.hard_delete_user("u1", claim_token="claim", admin_id="a1"),
            ),
        ],
    )
    async def test_change_clears_the_user_and_every_auth_entry(
        self, cached, inner, method, returns, call
    ):
        setattr(inner, method, AsyncMock(return_value=returns))
        await self._prime(cached, inner)

        assert await call(cached) == returns

        assert (await cached.get_user_by_id("u1"))["status"] == "changed"
        assert await cached.get_auth_context_by_key_hash("h1") is None
        assert await cached.get_auth_context_lightweight("h1") is None

    @pytest.mark.parametrize("method", ["bind_user_email", "bind_user_phone"])
    async def test_a_refused_bind_keeps_the_cache(self, cached, inner, method):
        """Nothing changed in the store, so nothing is evicted."""
        setattr(inner, method, AsyncMock(return_value=False))
        await self._prime(cached, inner)

        assert await getattr(cached, method)("u1", "value") is False

        assert (await cached.get_user_by_id("u1"))["status"] == "active"
        assert await cached.get_auth_context_by_key_hash("h1") == {"user_id": "u1"}

    @pytest.mark.parametrize(("created", "status"), [(True, "changed"), (False, "active")])
    async def test_a_phone_session_refreshes_the_user_only_when_created(
        self, cached, inner, created, status
    ):
        inner.create_phone_session = AsyncMock(return_value=created)
        await self._prime(cached, inner)

        assert await cached.create_phone_session(user_id="u1", session_id="s1") is created

        assert (await cached.get_user_by_id("u1"))["status"] == status
