"""Unit tests for KeyPool.add_key / remove_key dynamic mutation."""

from __future__ import annotations

import threading

import pytest

from serving.adapters.key_pool import KeyPool

pytestmark = pytest.mark.unit


def test_add_key_is_idempotent_for_existing_active_key():
    """Re-adding the same key returns the existing slot and does not duplicate."""
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    first = pool.add_key("k1")
    second = pool.add_key("k1")
    assert first == second == 1
    assert pool.size() == 2


def test_add_key_reactivates_removed_slot():
    """Adding back a previously removed key reuses the original slot index."""
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    assert pool.remove_key("k1") is True
    assert pool.size() == 1
    idx = pool.add_key("k1")
    assert idx == 1
    assert pool.size() == 2


def test_add_remove_are_lock_protected_under_concurrency():
    """Concurrent add/remove from many threads leaves the pool consistent."""
    pool = KeyPool(keys=["base"], provider_label="test")
    iterations = 200

    def worker(tag: str) -> None:
        for i in range(iterations):
            key = f"{tag}-{i}"
            pool.add_key(key)
            pool.remove_key(key)

    threads = [threading.Thread(target=worker, args=(f"t{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Only the original "base" key should remain active. Tombstones may be
    # present but size() filters them out.
    assert pool.size() == 1
    assert pool.snapshot_keys() == ["base"]


def test_add_key_made_available_for_acquire(monkeypatch):
    """Newly added keys participate in subsequent acquires immediately."""
    pool = KeyPool(keys=["k0"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    # k0 is the sole key, so a 429 gets free passes before it actually mutes
    # (see key_pool.py's sole-key backoff) — burn through those first.
    for _ in range(pool.SOLE_KEY_BACKOFF_THRESHOLD + 1):
        _, lease = pool.acquire("user-A")
        pool.release(lease, status_code=429)
    assert pool._keys[0].cooldown_until > fake_now[0]  # k0 now actually muted

    pool.add_key("k1")
    # With k0 muted, the freshly added key carries the next user.
    key, _ = pool.acquire("user-B")
    assert key == "k1"
