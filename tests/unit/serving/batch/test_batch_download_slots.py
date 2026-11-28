"""Rendered batch downloads take one of a process's few slots (M27).

A download renders its batch's rows on the event loop and holds a page of up
to ``PAGE_BYTES`` while its client reads, however slowly, and nothing limited
how many ran at once. Now each takes a slot, per owner and per process, given
back however the download ends, even when its response is never run; and each
response or request is released as soon as its line is rendered, and sent
about every ``_SEND_BYTES``, rather than kept until the page ends.

A client that reads, but only a little now and then, kept its slot until the
stream cap too; a download is now held to a minimum average rate, measured on
the time it waits on its client. The tests of that run the shipped settings on
a clock that moves only as the client and the body say.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from starlette.requests import Request

from serving.batch import delivery
from serving.servers import streaming_response
from serving.servers.routers import files
from serving.servers.streaming_response import SEND_PART_BYTES
from tests.unit.serving.batch.test_batch_delivery_pages import PagedStore

MIB = 1024 * 1024


async def _body(lines: int = 2):
    for n in range(lines):
        yield f"{n}\n".encode()


@pytest.fixture(autouse=True)
def _no_downloads(monkeypatch):
    monkeypatch.setattr(delivery, "_downloads", delivery.Counter())


async def test_an_owner_and_a_process_have_only_so_many_downloads_at_once(monkeypatch):
    monkeypatch.setattr(delivery, "MAX_DOWNLOADS", 3)
    monkeypatch.setattr(delivery, "MAX_DOWNLOADS_PER_OWNER", 2)
    alice = [delivery.hold_download(_body(), "alice") for _ in range(2)]
    assert all(held is not None for held in alice)
    assert delivery.hold_download(_body(), "alice") is None
    bob = delivery.hold_download(_body(), "bob")
    assert bob is not None
    # The process is full: someone else is refused too.
    assert delivery.hold_download(_body(), "carol") is None

    await alice[0].aclose()
    assert delivery.hold_download(_body(), "carol") is not None


async def test_a_slot_is_given_back_once_however_the_download_ends():
    finished = delivery.hold_download(_body(), "alice")
    assert [part async for part in finished] == [b"0\n", b"1\n"]
    await finished.aclose()

    async def failing():
        yield b"0\n"
        raise delivery.DownloadInterrupted("b")

    broken = delivery.hold_download(failing(), "alice")
    with pytest.raises(delivery.DownloadInterrupted):
        [part async for part in broken]

    # Closed before its first line, as a response does when its client left.
    unread = delivery.hold_download(_body(), "alice")
    await unread.aclose()
    await unread.aclose()

    assert dict(delivery._downloads) == {}


async def test_each_response_is_released_once_its_line_is_rendered():
    store = PagedStore(["completed"] * 3)
    seen: list[dict[str, Any]] = []
    result_page = store.result_page

    async def remembered(*args: Any, **kwargs: Any):
        page, more = await result_page(*args, **kwargs)
        seen.extend(page)
        return page, more

    store.result_page = remembered
    stream = delivery.stream_lines(store=store, batch_id="b", kind="all")
    await stream.__anext__()
    # The page is still held while the client reads; its responses are not.
    assert len(seen) == 3
    assert not any("response" in row or "response_text" in row for row in seen)
    await stream.aclose()


async def test_a_slot_comes_back_when_a_body_never_run_is_dropped():
    """A response built but never run neither reads nor closes its body."""
    held = delivery.hold_download(_body(), "alice")
    assert dict(delivery._downloads) == {"alice": 1}

    del held
    gc.collect()

    assert dict(delivery._downloads) == {}


def _stored_requests(count: int) -> list[dict[str, Any]]:
    """Rows as ``request_page`` returns them: each request still its stored text."""
    rows = []
    for n in range(1, count + 1):
        text = json.dumps({"model": "m", "input": f"q{n} ✓"}, ensure_ascii=False)
        rows.append(
            {"id": n, "custom_id": f"req-{n}", "request_text": text, "status": "failed", "bytes": 9}
        )
    return rows


async def test_a_request_export_sends_its_page_in_parts(monkeypatch):
    """A page of stored requests went out in one piece, rendered whole before it was sent."""
    monkeypatch.setattr(delivery, "_SEND_BYTES", 1)
    rows = _stored_requests(3)
    store = AsyncMock()
    store.take_read_lease.return_value = "lease"
    store.batch_intact.return_value = True
    store.request_page.return_value = (rows, False)

    stream = delivery.stream_requests(store=store, batch_id="b", url="/v1/embeddings")
    first = await anext(stream)
    # The client has the first line; the rest of the page is not rendered yet,
    # and what was sent is no longer held.
    assert "request" not in rows[0] and "request_text" not in rows[0]
    assert "request_text" in rows[1]
    parts = [first] + [part async for part in stream]

    assert len(parts) == 3
    assert b"".join(parts) == b"".join(
        json.dumps(
            {
                "custom_id": f"req-{n}",
                "method": "POST",
                "url": "/v1/embeddings",
                "body": {"model": "m", "input": f"q{n} ✓"},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        + b"\n"
        for n in (1, 2, 3)
    )


class _Clock:
    """A monotonic clock that moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(streaming_response, "time", SimpleNamespace(monotonic=fake.monotonic))
    return fake


def _scope() -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"spec_version": "2.3"},
        "method": "GET",
        "path": "/v1/files/file-output/content",
        "headers": [],
        "query_string": b"",
    }


async def _connected() -> dict[str, Any]:
    """An ASGI ``receive`` whose client never goes away."""
    await asyncio.Event().wait()
    return {"type": "http.disconnect"}


async def _download(
    body: Any,
    clock: _Clock,
    *,
    seconds_per_part: float,
    pauses: dict[int, float] | None = None,
    stall_at: int | None = None,
) -> list[dict[str, Any]]:
    """The body parts a client gets of a held download.

    The client takes each part in *seconds_per_part*, or the n-th in
    ``pauses[n]``, and reads nothing from part *stall_at* on: that send waits,
    in real time, until the response gives up on it.
    """
    scope = _scope()
    response = files.jsonl_download(Request(scope), body, headers={}, owner="alice")
    got: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        if message["type"] != "http.response.body":
            return
        if len(got) == stall_at:
            await asyncio.Event().wait()
        clock.now += (pauses or {}).get(len(got), seconds_per_part)
        await anyio.sleep(0)  # the send waits on the client meanwhile
        got.append(message)

    await response(scope, _connected, send)
    return got


async def _mebibytes(count: int, closed: list[bool] | None = None):
    try:
        for _ in range(count):
            yield b"x" * MIB
    finally:
        if closed is not None:
            closed.append(True)


def _ended(caplog) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if getattr(record, "event", None) in {"stream_send_too_slow", "stream_send_timeout"}
    ]


async def test_a_client_reading_below_the_minimum_rate_is_ended_and_frees_its_slot(clock, caplog):
    # 16 KiB/s gives a 64 KiB part 4 s. A client taking 4.5 s (about 14 KiB/s)
    # falls half a second behind on each, and is a minute behind after 120.
    assert SEND_PART_BYTES / delivery.DOWNLOAD_MIN_BYTES_PER_SECOND == 4.0
    assert delivery.DOWNLOAD_RATE_GRACE_SECONDS == 60.0
    closed: list[bool] = []
    with caplog.at_level(logging.WARNING):
        got = await _download(_mebibytes(16, closed), clock, seconds_per_part=4.5)

    # Ended about 8 MiB into 16, and the last part never went. (A send takes no
    # real time on this clock, so one that overruns its allowance still goes:
    # the download ends at the first send left none, the 129th part, where a
    # real clock cuts the 121st short.)
    assert 120 <= len(got) <= 128
    assert all(part["more_body"] for part in got)
    [record] = _ended(caplog)
    assert record.event == "stream_send_too_slow"
    assert f"after {len(got) * SEND_PART_BYTES} bytes" in record.getMessage()
    assert closed == [True]
    assert dict(delivery._downloads) == {}


async def test_a_client_reading_above_the_minimum_rate_gets_the_whole_download(clock, caplog):
    # About 18 KiB/s, far slower than a bad link: it gains half a second a part.
    with caplog.at_level(logging.WARNING):
        got = await _download(_mebibytes(16), clock, seconds_per_part=3.5)

    assert b"".join(part["body"] for part in got) == b"x" * (16 * MIB)
    assert got[-1]["more_body"] is False
    assert _ended(caplog) == []
    assert dict(delivery._downloads) == {}


async def test_time_spent_rendering_is_not_held_against_the_client(clock):
    async def slow_to_render():
        for _ in range(4):
            clock.now += 600  # ten minutes a MiB, all of it the gateway's own
            yield b"x" * MIB

    got = await _download(slow_to_render(), clock, seconds_per_part=0.0)

    assert b"".join(part["body"] for part in got) == b"x" * (4 * MIB)
    assert dict(delivery._downloads) == {}


async def test_the_warning_gives_the_rate_and_the_time_charged_beside_the_time_elapsed(
    clock, caplog
):
    async def slow_to_render():
        for _ in range(16):
            clock.now += 100  # the gateway's own time: elapsed, never charged
            yield b"x" * MIB

    with caplog.at_level(logging.WARNING):
        got = await _download(slow_to_render(), clock, seconds_per_part=4.5)

    [record] = _ended(caplog)
    found = re.search(
        r"after (\d+) bytes, taken at (\d+) bytes/s over the ([\d.]+)s spent waiting on "
        r"the client, of ([\d.]+)s since the response started",
        record.getMessage(),
    )
    assert found is not None, record.getMessage()
    sent, rate, waited, elapsed = (float(value) for value in found.groups())
    assert sent == len(got) * SEND_PART_BYTES
    assert rate == pytest.approx(sent / waited, abs=1)
    assert rate < delivery.DOWNLOAD_MIN_BYTES_PER_SECOND
    # Every part took the client 4.5 s, the one it was ended on too; the 100 s
    # rendering before each MiB it reached is elapsed time only.
    assert waited == pytest.approx(4.5 * (len(got) + 1))
    assert elapsed == pytest.approx(waited + 100 * (len(got) // 16 + 1))


async def test_a_client_faster_than_the_floor_may_spend_what_it_gained_on_pauses(clock, caplog):
    # At 1 s a part (64 KiB/s) the client gains 3 s on each, 96 s over its
    # first 32. It then pauses 50 s, under the send timeout, on each of the
    # next three: 150 s, more than the grace and those parts' own 12 s cover,
    # less than that and what it gained.
    pauses = {32: 50.0, 33: 50.0, 34: 50.0}
    assert all(pause < delivery.DOWNLOAD_SEND_TIMEOUT_SECONDS for pause in pauses.values())
    allowed = len(pauses) * SEND_PART_BYTES / delivery.DOWNLOAD_MIN_BYTES_PER_SECOND
    assert sum(pauses.values()) > delivery.DOWNLOAD_RATE_GRACE_SECONDS + allowed
    with caplog.at_level(logging.WARNING):
        got = await _download(_mebibytes(4), clock, seconds_per_part=1.0, pauses=pauses)

    assert b"".join(part["body"] for part in got) == b"x" * (4 * MIB)
    assert got[-1]["more_body"] is False
    assert _ended(caplog) == []
    assert dict(delivery._downloads) == {}


async def test_a_stalled_client_with_more_time_in_hand_than_the_send_timeout_meets_the_timeout(
    clock, caplog, monkeypatch
):
    # The send timeout is shortened so the stall ends in real time; on the
    # clock, 32 parts at 1 s leave the client 60 + 33 * 4 - 32 = 160 s in hand,
    # more than the timeout: the timeout ends it, not the floor.
    monkeypatch.setattr(files, "DOWNLOAD_SEND_TIMEOUT_SECONDS", 0.05)
    closed: list[bool] = []
    with caplog.at_level(logging.WARNING):
        got = await _download(_mebibytes(4, closed), clock, seconds_per_part=1.0, stall_at=32)

    assert len(got) == 32
    assert [record.event for record in _ended(caplog)] == ["stream_send_timeout"]
    assert closed == [True]
    assert dict(delivery._downloads) == {}


@pytest.mark.parametrize(
    "limits",
    [
        {"min_send_rate": 0, "send_rate_grace": 60.0},
        {"min_send_rate": -1.0, "send_rate_grace": 60.0},
        {"min_send_rate": 16384},
        {"min_send_rate": 16384, "send_rate_grace": 0.0},
        {"min_send_rate": 16384, "send_rate_grace": -1.0},
    ],
)
def test_a_minimum_send_rate_needs_a_positive_rate_and_a_positive_grace(limits):
    # Without a grace, the first send that had to wait would end the response.
    with pytest.raises(ValueError, match="min_send_rate"):
        streaming_response.ClosingStreamingResponse(_body(), **limits)


def test_a_response_without_a_minimum_send_rate_takes_any_grace():
    response = streaming_response.ClosingStreamingResponse(_body(), send_rate_grace=0.0)
    assert response.min_send_rate is None
    paced = streaming_response.ClosingStreamingResponse(
        _body(), min_send_rate=16384, send_rate_grace=60.0
    )
    assert (paced.min_send_rate, paced.send_rate_grace) == (16384, 60.0)
