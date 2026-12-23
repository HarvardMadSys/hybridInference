"""Which tables a history window is read from: the samples up to a day, the rollups beyond."""

from __future__ import annotations

import pytest

from serving.openinfra import store

#: A time on a 20-minute, an hour and a two-hour boundary.
NOW = 1_800_000_000_000
HOUR = 3_600_000
MINUTE = 60_000


class FakeConn:
    """Records every statement; a rollup read finds a row only while *rollups* is true."""

    def __init__(self, *, rollups: bool = True) -> None:
        self.rollups = rollups
        self.statements: list[tuple[str, tuple]] = []

    async def execute(self, sql, *args):
        self.statements.append((sql, args))
        return "SET"

    async def fetch(self, sql, *args):
        self.statements.append((sql, args))
        if "_rollups" in sql and not self.rollups:
            return []
        return [{"id": "row"}]

    def reads(self, table_kind: str) -> list[tuple[str, tuple]]:
        """The reads of ``_samples`` or ``_rollups`` tables."""
        return [(sql, args) for sql, args in self.statements if f"_{table_kind} " in sql]


@pytest.mark.parametrize(
    ("hours", "grain"),
    [(168, 300_000), (168, 20_000), (72, 60_000), (48, 5_000), (48, 1_000)],
)
async def test_a_long_window_at_a_fine_grain_is_drawn_from_the_twenty_minute_rollups(hours, grain):
    conn = FakeConn()
    history = await store.load_history(conn, hours, grain=grain, now=NOW)
    assert history["grain_ms"] == store.GRAIN_20M
    assert conn.reads("samples") == []
    rollups = conn.reads("rollups")
    assert len(rollups) == 3
    # The 20-minute rollups as they are, from the start of the window.
    assert all(args[:2] == (store.GRAIN_20M, NOW - hours * HOUR) for _, args in rollups)


@pytest.mark.parametrize(
    ("hours", "grain", "served"),
    [
        (168, None, store.GRAIN_1H),
        (48, None, store.GRAIN_1H),
        (168, store.GRAIN_20M, store.GRAIN_20M),
        (168, store.GRAIN_1H, store.GRAIN_1H),
    ],
)
async def test_a_long_window_at_a_rollup_grain_reads_those_rollups(hours, grain, served):
    conn = FakeConn()
    history = await store.load_history(conn, hours, grain=grain, now=NOW)
    assert history["grain_ms"] == served
    assert conn.reads("samples") == []
    assert {args[0] for _, args in conn.reads("rollups")} == {served}


@pytest.mark.parametrize(
    ("grain", "base"),
    [(2 * HOUR, store.GRAIN_1H), (6 * HOUR, store.GRAIN_1H), (40 * MINUTE, store.GRAIN_20M)],
)
async def test_a_multiple_of_a_rollup_grain_gathers_those_rollups(grain, base):
    conn = FakeConn()
    history = await store.load_history(conn, 168, grain=grain, now=NOW - 5 * MINUTE)
    assert history["grain_ms"] == grain
    assert conn.reads("samples") == []
    rollups = conn.reads("rollups")
    assert len(rollups) == 3
    # From the rollups of the grain that divides it, in whole buckets of its own.
    since = store.bucket_start(NOW - 5 * MINUTE - 168 * HOUR, grain)
    for sql, args in rollups:
        assert "GROUP BY" in sql
        assert args[:2] == (base, since)
        assert args[-1] == grain


@pytest.mark.parametrize(
    ("hours", "grain", "served"),
    [
        (24, 300_000, 300_000),
        (24, 5_000, 5_000),
        (2, None, store.GRAIN_1M),
        (0.25, None, 5_000),
    ],
)
async def test_a_window_of_a_day_or_less_is_computed_from_the_samples(hours, grain, served):
    conn = FakeConn()
    history = await store.load_history(conn, hours, grain=grain, now=NOW - 5 * MINUTE)
    assert history["grain_ms"] == served
    assert conn.reads("rollups") == []
    samples = conn.reads("samples")
    assert len(samples) == 3
    since = store.bucket_start(NOW - 5 * MINUTE - int(hours * HOUR), served)
    assert all(args[1] == since and args[-1] == served for _, args in samples)
    # With room to group them in memory, for the rest of the read's transaction.
    assert conn.statements[0] == (f"SET LOCAL work_mem = '{store.HISTORY_WORK_MEM}'", ())


async def test_a_day_at_its_own_spacing_reads_the_twenty_minute_rollups():
    conn = FakeConn()
    history = await store.load_history(conn, 24, now=NOW)
    assert history["grain_ms"] == store.GRAIN_20M
    assert conn.reads("samples") == []


@pytest.mark.parametrize(
    ("hours", "grain", "served"),
    [
        # A spacing asked for is kept; the window's own falls to a minute.
        (168, 300_000, 300_000),
        (48, 5_000, 5_000),
        (168, None, store.GRAIN_1M),
        (168, store.GRAIN_20M, store.GRAIN_20M),
    ],
)
async def test_a_long_window_without_rollups_reads_only_its_last_day_of_samples(
    hours, grain, served
):
    conn = FakeConn(rollups=False)
    history = await store.load_history(conn, hours, grain=grain, now=NOW - 5 * MINUTE)
    assert history["grain_ms"] == served
    samples = conn.reads("samples")
    assert len(samples) == 3
    since = store.bucket_start(NOW - 5 * MINUTE - 24 * HOUR, served)
    assert all(args[0] == since // store.SAMPLE_MS and args[1] == since for _, args in samples)


async def test_a_day_without_rollups_reads_its_samples_as_before():
    conn = FakeConn(rollups=False)
    history = await store.load_history(conn, 24, now=NOW - 5 * MINUTE)
    assert history["grain_ms"] == store.GRAIN_1M
    since = store.bucket_start(NOW - 5 * MINUTE - 24 * HOUR, store.GRAIN_1M)
    assert all(args[1] == since for _, args in conn.reads("samples"))


async def test_without_a_limit_any_window_is_computed_from_the_samples():
    """As an administrator's export reads it."""
    conn = FakeConn()
    history = await store.load_history(conn, 168, grain=60_000, now=NOW, sample_hours=None)
    assert history["grain_ms"] == 60_000
    assert conn.reads("rollups") == []
    since = NOW - 168 * HOUR
    assert all(args[1] == since for _, args in conn.reads("samples"))


async def test_a_fine_history_is_converted_in_turns(monkeypatch):
    rows = [{"id": "gpu-1", "gpu_id": "gpu-1", "ts": i} for i in range(3 * store.ROWS_PER_TURN)]
    turns = 0

    async def sleep(delay):
        nonlocal turns
        turns += 1

    monkeypatch.setattr(store.asyncio, "sleep", sleep)
    points = await store._points(rows)
    assert points == [{"gpu_id": "gpu-1", "ts": i} for i in range(len(rows))]
    assert turns == 3
