"""An engine its proxy stopped on purpose: told apart from one that is down, from ingest to the live view."""

from __future__ import annotations

from serving.openinfra import store

NOW = 1_800_000_000_000


def test_a_silent_idle_engine_reads_as_offline():
    """A reporter that stops posting leaves its idle engine offline, as any other row."""
    rows = [
        {"id": "quiet", "status": "idle", "last_seen_at": NOW - store.STALE_MS - 1},
        {"id": "fresh", "status": "idle", "last_seen_at": NOW - 1_000},
    ]
    assert [row["status"] for row in store._live(rows, NOW)] == ["offline", "idle"]
