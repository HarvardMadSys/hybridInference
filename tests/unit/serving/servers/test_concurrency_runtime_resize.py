"""Tests for runtime-resizable UserConcurrencyLimiter."""

from __future__ import annotations

import pytest

from serving.servers.concurrency import (
    UserConcurrencyLimiter,
)


@pytest.mark.asyncio
async def test_decrease_does_not_kill_in_flight_but_blocks_new():
    """Lowering the cap below current in_use leaves in-flight requests alone
    but rejects further acquires until the user drains."""
    limits = {"free": 3, "pro": 3, "internal": 10, "admin": 10}

    async def provider() -> dict[str, int]:
        return dict(limits)

    limiter = UserConcurrencyLimiter(provider)
    for _ in range(3):
        granted, _, _ = await limiter.try_acquire("u1", "free", False)
        assert granted

    # Drop cap to 1 while in_use=3.
    limits["free"] = 1

    # New acquires must fail while in_use > new cap.
    granted, cap, _ = await limiter.try_acquire("u1", "free", False)
    assert not granted
    assert cap == 1

    # Release until in_use is below the new cap.
    limiter.release("u1")
    limiter.release("u1")
    limiter.release("u1")
    granted, cap, _ = await limiter.try_acquire("u1", "free", False)
    assert granted
    assert cap == 1


@pytest.mark.asyncio
async def test_provider_error_falls_back_to_registry_defaults():
    """If the provider raises, the limiter uses registry defaults."""

    async def boom() -> dict[str, int]:
        raise RuntimeError("db offline")

    limiter = UserConcurrencyLimiter(boom)
    # Free default is 3 (per RUNTIME_SETTINGS_REGISTRY).
    granted, cap, label = await limiter.try_acquire("u1", "free", False)
    assert granted
    assert cap == 3
    assert label == "free"
