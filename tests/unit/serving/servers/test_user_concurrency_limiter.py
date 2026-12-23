"""Unit tests for UserConcurrencyLimiter and _UserSlot."""

import asyncio
import logging

import pytest

from serving.servers.concurrency import (
    UNLIMITED_CONCURRENCY,
    UserConcurrencyLimiter,
    _UserSlot,
    static_limits_provider,
)

LIMITS = {"free": 1, "pro": 3, "internal": 10, "admin": 10}


def _limiter() -> UserConcurrencyLimiter:
    return UserConcurrencyLimiter(static_limits_provider(LIMITS))


# ----------------------------- _UserSlot --------------------------------


def test_user_slot_release_frees_capacity():
    slot = _UserSlot(capacity=1, role="free")
    assert slot.try_acquire() is True
    assert slot.try_acquire() is False
    slot.release()
    assert slot.try_acquire() is True


def test_user_slot_release_clamped_at_zero():
    slot = _UserSlot(capacity=1, role="free")
    # release with no acquire must not go negative
    slot.release()
    slot.release()
    assert slot.in_use == 0


# ------------------------ UserConcurrencyLimiter ------------------------


@pytest.mark.asyncio
async def test_release_frees_a_slot():
    lim = _limiter()
    user_id = "user-1"
    await lim.try_acquire(user_id, "free", is_admin=False)
    granted, _, _ = await lim.try_acquire(user_id, "free", is_admin=False)
    assert granted is False
    lim.release(user_id)
    granted, _, _ = await lim.try_acquire(user_id, "free", is_admin=False)
    assert granted is True


@pytest.mark.asyncio
async def test_release_unknown_user_is_idempotent():
    lim = _limiter()
    # Must not raise when releasing a user we never saw
    lim.release("never-seen")


@pytest.mark.asyncio
async def test_concurrent_acquires_respect_capacity():
    """Even with many concurrent tasks, capacity is not exceeded."""
    lim = _limiter()
    user_id = "pro-1"  # capacity 3

    raw = await asyncio.gather(
        *[lim.try_acquire(user_id, "pro", is_admin=False) for _ in range(20)]
    )
    # Unpack the (granted, capacity, role_label) tuples
    granted_flags = [r[0] for r in raw]
    # Exactly 3 should win
    assert granted_flags.count(True) == 3
    assert granted_flags.count(False) == 17


# Prometheus-backed metric assertions removed: the prometheus stack was
# dropped from the project; the metric symbols are now no-op shims and there
# is no REGISTRY to scrape. Limiter behavior is covered by the tests above.


# ------------------- per-user max_concurrent_requests override -------------------


# ---------------------- unlimited (0) sentinel cap ----------------------


def test_user_slot_zero_capacity_never_rejects():
    """capacity == UNLIMITED_CONCURRENCY grants every acquire but still counts."""
    slot = _UserSlot(capacity=UNLIMITED_CONCURRENCY, role="admin")
    for _ in range(1000):
        assert slot.try_acquire() is True
    assert slot.in_use == 1000


async def test_a_refusal_logs_one_line_with_the_limit(caplog):
    limiter = _limiter()
    await limiter.try_acquire("u1", "free", False)
    with caplog.at_level(logging.INFO, logger="serving.servers.concurrency"):
        granted, _, _ = await limiter.try_acquire("u1", "free", False)

    assert granted is False
    [record] = caplog.records
    assert record.getMessage() == "concurrency_rejected"
    assert (record.user_id, record.role, record.limit) == ("u1", "free", 1)
