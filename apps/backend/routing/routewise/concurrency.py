"""Production concurrency slot manager for S_C (K=0 binary gate).

Manages concurrency-limited subscription slots with a simple binary gate:
admit if slots are available, reject otherwise.  No queue (K=0), no eviction,
no value-density tracking.

The K=0 design is the simplest correct model for concurrency-limited
subscriptions.  The upgrade path to K>0 (CAPQ-style queue with eviction)
is clean because K=0 is the degenerate case of K>0.

Thread safety: all reads and writes of mutable state (``_limit`` and ``_active``)
are protected by a ``threading.Lock``.  Critical sections are short (no awaits
held), matching the router-owned lock pattern used elsewhere in the codebase.
"""

from __future__ import annotations

import threading


class ConcurrencyManager:
    """Concurrency slot manager for one S_C pool (K=0 binary gate).

    One instance per ``concurrency_pool``; routes sharing a subscription
    declare the same pool id and therefore share these slots.

    Args:
        limit: Maximum concurrent requests for the pool (route-level
            ``concurrency.limit``).
    """

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError(f"concurrency limit must be >= 1, got {limit}")
        self._limit: int = int(limit)
        self._active: int = 0
        self._lock = threading.Lock()

    @property
    def limit(self) -> int:
        """Maximum concurrent slots."""
        with self._lock:
            return self._limit

    @property
    def active(self) -> int:
        """Currently occupied slots."""
        with self._lock:
            return self._active

    @property
    def available(self) -> int:
        """Slots available for immediate admission."""
        with self._lock:
            return max(0, self._limit - self._active)

    def try_acquire(self) -> bool:
        """Atomically acquire one slot. Returns False if at capacity."""
        with self._lock:
            if self._active < self._limit:
                self._active += 1
                return True
            return False

    def update_limit(self, limit: int) -> None:
        """Update slot capacity without resetting active reservations."""
        if limit < 1:
            raise ValueError(f"concurrency limit must be >= 1, got {limit}")
        with self._lock:
            self._limit = int(limit)

    def release(self) -> None:
        """Release one slot. Guards against underflow."""
        with self._lock:
            if self._active > 0:
                self._active -= 1
