"""Runtime resolver for admin-disabled upstream providers.

A provider label present in the snapshot is treated as fully unavailable:
the router zeroes the weight of every adapter whose ``config.provider`` matches,
so both weighted selection and fallback loops skip it. The snapshot is read
synchronously during routing (mirroring :class:`WeightOverrideResolver`), so it
holds a plain in-process set refreshed from the operational store.
"""

from __future__ import annotations

from threading import RLock
from typing import Any


class DisabledProviderResolver:
    """Hold the set of disabled provider labels for synchronous routing reads.

    A local write advances the generation, so a reload that read its rows before
    the write cannot undo it.
    """

    def __init__(self, store: Any) -> None:
        self._store = store
        self._disabled: frozenset[str] = frozenset()
        self._generation = 0
        self._lock = RLock()

    async def load_all(self) -> bool:
        """Reload the disabled set and return whether its contents changed.

        A local write during the read makes the rows stale, so they are read
        again: returning would hide a change another process made.

        Raises:
            RuntimeError: If local writes overlapped every read.
        """
        for _attempt in range(3):
            with self._lock:
                generation = self._generation
            rows = await self._store.list_disabled_providers()
            disabled = frozenset(str(row["provider"]) for row in rows)
            with self._lock:
                if generation != self._generation:
                    continue
                changed = disabled != self._disabled
                self._disabled = disabled
                return changed
        raise RuntimeError("local writes kept overlapping the read of the disabled providers")

    def is_disabled(self, provider: str) -> bool:
        """Return whether a provider label is currently disabled (sync snapshot)."""
        with self._lock:
            return provider in self._disabled

    def set_disabled(self, provider: str) -> None:
        """Update the snapshot after a successful admin disable."""
        with self._lock:
            self._generation += 1
            self._disabled = self._disabled | {provider}

    def clear_disabled(self, provider: str) -> None:
        """Update the snapshot after a successful admin re-enable."""
        with self._lock:
            self._generation += 1
            self._disabled = self._disabled - {provider}
