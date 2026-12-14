from __future__ import annotations

import asyncio

import pytest

from serving.stream import (
    StreamQueue,
    StreamText,
    pump_stream,
)

# -- the reader a streaming response consumes its upstream through ---------------

_END = object()


class _Upstream:
    """An upstream that counts what it produced and whether it was closed."""

    def __init__(self, chunks: int, size: int = 8, fail_after: int | None = None) -> None:
        self.chunks, self.size, self.fail_after = chunks, size, fail_after
        self.produced = 0
        self.closed = False

    async def stream(self):
        try:
            for index in range(self.chunks):
                if self.fail_after is not None and index == self.fail_after:
                    raise RuntimeError("upstream reset")
                self.produced += 1
                yield f"{index:0{self.size}d}"
                await asyncio.sleep(0)
        finally:
            self.closed = True


async def _let_it_run() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_reader_waiting_on_a_full_queue_is_torn_down_and_closes_its_upstream():
    upstream = _Upstream(10_000)
    queue = StreamQueue(max_items=4)
    task = asyncio.create_task(pump_stream(upstream.stream(), queue, end=_END))
    await _let_it_run()
    assert queue.full()  # the client is gone; the reader waits to put the next

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    # Closed at once, which ends the upstream request and gives back its slot.
    assert upstream.closed
    assert queue.qsize() == 4  # nothing more was put on the way out


@pytest.mark.asyncio
async def test_a_chunk_larger_than_the_byte_bound_still_goes_in():
    queue = StreamQueue(max_bytes=10)
    await asyncio.wait_for(queue.put("x" * 100), timeout=1)
    assert queue.full()
    assert await queue.get() == "x" * 100
    assert not queue.full()


# -- how each layer keeps the text it relays ---------------------------------------


def test_stream_text_refuses_what_a_string_append_refused():
    with pytest.raises(TypeError):
        StreamText().append(7)  # type: ignore[arg-type]
