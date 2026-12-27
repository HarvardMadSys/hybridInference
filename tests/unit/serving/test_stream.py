from __future__ import annotations

import asyncio
import json

import pytest

from serving.stream import (
    PreparedSSEEvent,
    ReusableTimeout,
    StreamQueue,
    StreamText,
    _stream_chunk_upper_bound,
    decode_sse_json,
    format_sse_frame,
    format_sse_frame_bytes,
    make_stream_chunk,
    pump_stream,
    stream_chunk_size,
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


@pytest.mark.asyncio
async def test_stream_queue_bounds_structured_dict_chunks_and_does_not_drift_on_mutation():
    queue = StreamQueue(max_bytes=200)
    standard = make_stream_chunk(model="m", content="a" * 80, completion_id="chatcmpl-1")
    await asyncio.wait_for(queue.put(standard), timeout=1)
    assert queue.full()

    # Mutating a queued dict must not corrupt the queue's byte accounting on get().
    standard["choices"][0]["delta"]["content"] = "short"
    got = await queue.get()
    assert got is standard
    assert queue._bytes == 0
    assert not queue.full()

    # Non-standard dicts (e.g. extra keys or large tool arguments) also trigger the bound.
    padded = {"choices": [{"delta": {"role": "assistant"}}], "padding": "x" * 250}
    assert stream_chunk_size(padded) >= 250
    await asyncio.wait_for(queue.put(padded), timeout=1)
    assert queue.full()
    assert await queue.get() is padded
    assert queue._bytes == 0


def test_format_sse_frame_serializes_dicts_and_passes_control_lines_through():
    chunk = make_stream_chunk(model="m", content="hi", completion_id="chatcmpl-1")
    rendered = format_sse_frame(chunk)
    assert rendered.startswith("data: ") and rendered.endswith("\n\n")
    assert '"content": "hi"' in rendered
    assert format_sse_frame("data: [DONE]\n\n") == "data: [DONE]\n\n"
    assert format_sse_frame(": keepalive\n\n") == ": keepalive\n\n"
    assert format_sse_frame(b" ") == b" "


@pytest.mark.parametrize(
    "payload",
    [
        make_stream_chunk(model="m", content="a" * 500, completion_id="chatcmpl-1"),
        make_stream_chunk(model="m", content='"' * 6000, completion_id="chatcmpl-1"),
        make_stream_chunk(model="m", content='\x00\n\\"' * 500, completion_id="chatcmpl-1"),
        make_stream_chunk(model="m", content="中" * 1200, completion_id="chatcmpl-1"),
        make_stream_chunk(model="m", content="🚀" * 500, completion_id="chatcmpl-1"),
        make_stream_chunk(model="m", content="é" * 500, completion_id="chatcmpl-1"),
        make_stream_chunk(
            model="m", content="hello " * 100 + '中文测试🚀🎉\n"\\', completion_id="chatcmpl-1"
        ),
        # Lone surrogates must serialize cleanly without raising UnicodeEncodeError.
        {"choices": [{"delta": {"role": "assistant"}}], "padding": "\ud800\udfff" * 200},
        # Large arbitrary-precision integers (within Python's int_max_str_digits).
        {
            "choices": [{"delta": {"role": "assistant"}}],
            "big_int": 10**2000,
            "neg_int": -(10**1500),
        },
        {"choices": [{"delta": {"role": "assistant"}}], "中文键": ["🚀" * 50, ("中" * 50,)]},
    ],
)
def test_stream_chunk_size_matches_exact_wire_bytes_and_upper_bound_never_underestimates(payload):
    wire_bytes = len(format_sse_frame(payload).encode("utf-8"))
    assert stream_chunk_size(payload) == wire_bytes
    assert _stream_chunk_upper_bound(payload) >= wire_bytes


def test_stream_chunk_size_handles_raw_non_ascii_surrogates_huge_ints_and_deep_nesting():
    raw_cjk = "data: " + "中" * 100 + "\n\n"
    assert stream_chunk_size(raw_cjk) == len(raw_cjk.encode("utf-8"))
    raw_emoji = ": " + "🚀" * 20 + "\n\n"
    assert stream_chunk_size(raw_emoji) == len(raw_emoji.encode("utf-8"))
    raw_surrogate = ": \ud800\n\n"
    assert stream_chunk_size(raw_surrogate) == len(raw_surrogate.encode("utf-8", "surrogatepass"))
    assert _stream_chunk_upper_bound(raw_surrogate) >= stream_chunk_size(raw_surrogate)
    assert stream_chunk_size(b"hello") == 5
    assert stream_chunk_size(object()) == 0

    # Integers exceeding sys.get_int_max_str_digits() fall back cleanly without ValueError.
    huge_int_chunk = {"choices": [], "huge": 10**5000}
    assert stream_chunk_size(huge_int_chunk) >= 5000

    # Deeply nested dicts must not hit RecursionError.
    deep: dict[str, object] = {}
    cur = deep
    for _ in range(1500):
        nxt: dict[str, object] = {}
        cur["a"] = nxt
        cur = nxt
    assert stream_chunk_size(deep) > 1500


@pytest.mark.asyncio
async def test_stream_queue_does_zero_json_dumps_on_steady_state_and_burst_below_cap(monkeypatch):
    dumps_calls = 0
    real_dumps = json.dumps

    def counting_dumps(*args, **kwargs):
        nonlocal dumps_calls
        dumps_calls += 1
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(json, "dumps", counting_dumps)

    queue = StreamQueue(max_items=64, max_bytes=1_048_576)
    # Steady-state 1-in 1-out streaming: 0 sizing calls, 0 json.dumps.
    for i in range(50):
        chunk = make_stream_chunk(model="m", content=f"tok{i}", completion_id="chatcmpl-1")
        await queue.put(chunk)
        assert await queue.get() is chunk
    # Burst of 20 small chunks: upper bound (~20 KiB) << 1 MiB, still 0 json.dumps.
    burst = [
        make_stream_chunk(model="m", content=f"b{i}", completion_id="chatcmpl-1") for i in range(20)
    ]
    for chunk in burst:
        await queue.put(chunk)
    assert not queue.full()
    for chunk in burst:
        assert await queue.get() is chunk
    assert queue._bytes == 0
    assert dumps_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("padding", "count", "max_bytes", "expect_full"),
    [
        # 100 * ("中" * 1200) -> exact 731,700 B < 1,000,000 B (upper bound > 1 MB, exact refines to False).
        ("中" * 1200, 100, 1_000_000, False),
        # 100 * ('"' * 6000) -> exact 1,211,700 B >= 1,000,000 B (escapes double length -> True).
        ('"' * 6000, 100, 1_000_000, True),
        # Emoji & lone surrogates enforce exact wire bounds without raising.
        ("🚀" * 100, 1, 1000, True),
        ("\ud800" * 200, 1, 1000, True),
    ],
)
async def test_stream_queue_enforces_exact_wire_byte_bound_both_directions(
    padding, count, max_bytes, expect_full
):
    queue = StreamQueue(max_items=count + 10, max_bytes=max_bytes)
    chunks = [
        {
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"role": "assistant"}}],
            "padding": padding,
        }
        for _ in range(count)
    ]
    exact_total = sum(len(format_sse_frame(c).encode("utf-8")) for c in chunks)
    assert (exact_total >= max_bytes) is expect_full

    enqueued = 0
    for chunk in chunks:
        if queue.full():
            break
        await asyncio.wait_for(queue.put(chunk), timeout=1)
        enqueued += 1

    assert queue.full() is expect_full
    if not expect_full:
        assert enqueued == count
    for _ in range(enqueued):
        await queue.get()
    assert queue._bytes == 0
    assert not queue.full()


@pytest.mark.asyncio
async def test_reusable_timeout_arms_single_timer_handle_across_many_frames(monkeypatch):
    """Steady-state streaming reuses one TimerHandle instead of rebuilding per frame."""
    loop = asyncio.get_running_loop()
    call_at_count = 0
    real_call_at = loop.call_at

    def counting_call_at(*args, **kwargs):
        nonlocal call_at_count
        call_at_count += 1
        return real_call_at(*args, **kwargs)

    monkeypatch.setattr(loop, "call_at", counting_call_at)
    timer = ReusableTimeout()
    try:
        for _ in range(200):
            with timer.arm(10.0):
                await asyncio.sleep(0)
    finally:
        timer.close()

    assert call_at_count == 1
    assert timer._handle is None


@pytest.mark.asyncio
async def test_reusable_timeout_dormant_between_awaits_and_rearms_after_pause():
    """Time spent outside ``with timer.arm(...)`` (e.g. consumer backpressure) never fires it."""
    timer = ReusableTimeout()
    try:
        with timer.arm(0.03):
            await asyncio.sleep(0)
        # Sleep well past the armed handle's deadline while disarmed.
        await asyncio.sleep(0.09)
        assert timer._handle is None

        # Next await re-arms cleanly and expires accurately on a real stall.
        with pytest.raises(TimeoutError), timer.arm(0.04):
            await asyncio.sleep(5.0)
    finally:
        timer.close()


@pytest.mark.asyncio
async def test_reusable_timeout_reschedules_stale_handle_and_expires_accurately():
    """Advancing the deadline defers expiry to the full delay of the stalled await."""
    loop = asyncio.get_running_loop()
    timer = ReusableTimeout()
    try:
        # Arm initial handle for t0 + 0.06s.
        with timer.arm(0.06):
            await asyncio.sleep(0.03)
        # Second await pushes deadline to t0 + 0.09s; initial handle wakes at t0 + 0.06s
        # and must reschedule rather than expiring early.
        start = loop.time()
        with pytest.raises(TimeoutError), timer.arm(0.06):
            await asyncio.sleep(5.0)
        elapsed = loop.time() - start
        assert elapsed >= 0.045
    finally:
        timer.close()


@pytest.mark.asyncio
async def test_reusable_timeout_preserves_external_cancellation_including_race():
    """External cancellation always propagates as CancelledError, never TimeoutError."""
    started = asyncio.Event()
    timer = ReusableTimeout()

    async def worker() -> None:
        try:
            with timer.arm(5.0):
                started.set()
                await asyncio.sleep(10.0)
        finally:
            timer.close()

    task = asyncio.create_task(worker())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Race: both timer expiry and an external cancel hit the same task.
    timer2 = ReusableTimeout()
    ready = asyncio.Event()

    async def racing_worker() -> None:
        try:
            with timer2.arm(0.02):
                ready.set()
                await asyncio.sleep(10.0)
        finally:
            timer2.close()

    task2 = asyncio.create_task(racing_worker())
    await ready.wait()
    orig_on_timeout = timer2._on_timeout

    def _on_timeout_and_external_cancel() -> None:
        orig_on_timeout()
        task2.cancel()

    assert timer2._handle is not None
    timer2._handle.cancel()
    timer2._handle = asyncio.get_running_loop().call_soon(_on_timeout_and_external_cancel)
    with pytest.raises(asyncio.CancelledError):
        await task2


@pytest.mark.asyncio
async def test_reusable_timeout_shortened_delay_and_zero_delay():
    """Shortening delay eagerly replaces the long handle; delay <= 0 expires immediately."""
    timer = ReusableTimeout()
    try:
        with timer.arm(60.0):
            await asyncio.sleep(0)
        with pytest.raises(TimeoutError), timer.arm(0.03):
            await asyncio.sleep(5.0)
        with pytest.raises(TimeoutError), timer.arm(0.0):
            await asyncio.sleep(5.0)
    finally:
        timer.close()


@pytest.mark.asyncio
async def test_reusable_timeout_task_hop_cancels_active_task_not_creator():
    """If an async generator hops tasks, expiry cancels the awaiting task, not the creator."""
    timer = ReusableTimeout()
    try:
        with timer.arm(10.0):
            await asyncio.sleep(0)

        async def second_task() -> None:
            with timer.arm(0.03):
                await asyncio.sleep(5.0)

        with pytest.raises(TimeoutError):
            await asyncio.create_task(second_task())
        current = asyncio.current_task()
        assert current is not None and current.cancelling() == 0
    finally:
        timer.close()


def test_decode_sse_json_fast_path_nan_and_malformed():
    assert decode_sse_json('{"a": 1, "b": "hi"}') == {"a": 1, "b": "hi"}
    assert decode_sse_json(b'{"a": 2}') == {"a": 2}
    # Non-RFC NaN / Infinity falls back to stdlib json.loads.
    parsed = decode_sse_json('{"v": NaN}')
    assert parsed["v"] != parsed["v"]
    with pytest.raises(json.JSONDecodeError):
        decode_sse_json("{broken")


def test_format_sse_frame_bytes_compact_utf8_and_surrogate_fallback():
    chunk = make_stream_chunk(model="m", content="hello 中文", completion_id="chatcmpl-1")
    rendered = format_sse_frame_bytes(chunk)
    assert isinstance(rendered, bytes)
    assert rendered.startswith(b"data: ") and rendered.endswith(b"\n\n")
    assert json.loads(rendered[6:]) == chunk
    # Lone surrogate falls back to stdlib json.dumps cleanly.
    surrogate_chunk = {"choices": [{"delta": {"content": "\ud800"}}]}
    surrogate_wire = format_sse_frame_bytes(surrogate_chunk)
    assert surrogate_wire.startswith(b"data: ") and surrogate_wire.endswith(b"\n\n")
    assert json.loads(surrogate_wire[6:]) == surrogate_chunk
    assert format_sse_frame_bytes("data: [DONE]\n\n") == b"data: [DONE]\n\n"
    assert format_sse_frame_bytes(b": keepalive\n\n") == b": keepalive\n\n"


@pytest.mark.parametrize(
    ("content", "finish_reason"),
    [
        ("hello world", None),
        ('\x00\x01"\\\n\t', None),
        ("你好世界", "stop"),
        ("\U0001f680\U0001f525" * 16, None),
    ],
)
def test_stream_chunk_upper_bound_fast_path_never_underestimates(content, finish_reason):
    chunk = make_stream_chunk(
        model="deepseek-r1-中文",
        content=content,
        completion_id="chatcmpl-1234567890",
        finish_reason=finish_reason,
    )
    assert _stream_chunk_upper_bound(chunk) >= stream_chunk_size(chunk)


@pytest.mark.asyncio
async def test_stream_queue_accounts_prepared_sse_event_exact_wire_bytes():
    wire = b'event: content_block_delta\ndata: {"type":"content_block_delta"}\n\n'
    ev = PreparedSSEEvent(
        "content_block_delta",
        None,
        wire,
        delta_index=0,
        delta_kind="text_delta",
        delta_text="hi",
    )
    assert stream_chunk_size(ev) == len(wire)
    assert _stream_chunk_upper_bound(ev) == len(wire)
    queue = StreamQueue(max_bytes=len(wire))
    await queue.put(ev)
    assert queue.full()
    assert await queue.get() is ev
    assert not queue.full()


@pytest.mark.asyncio
async def test_await_in_context_preserves_single_context_across_yields():
    """``await_in_context`` runs every ``__anext__`` and ``aclose`` step in one ``Context``."""
    import contextvars

    from serving.stream import await_in_context

    var: contextvars.ContextVar[str] = contextvars.ContextVar("test_sse6_var", default="unset")
    seen: list[str] = []

    async def gen():
        tok = var.set("inside-gen")
        try:
            seen.append(var.get())
            yield "one"
            await asyncio.sleep(0)
            seen.append(var.get())
            yield "two"
        finally:
            var.reset(tok)
            seen.append(f"finally:{var.get()}")

    tok_outer = var.set("stream-ctx")
    try:
        ctx = contextvars.copy_context()
    finally:
        var.reset(tok_outer)

    assert var.get() == "unset"
    it = aiter(gen())
    assert await await_in_context(it.__anext__(), ctx) == "one"
    assert await await_in_context(it.__anext__(), ctx) == "two"
    with pytest.raises(StopAsyncIteration):
        await await_in_context(it.__anext__(), ctx)
    assert var.get() == "unset"
    assert seen == ["inside-gen", "inside-gen", "finally:stream-ctx"]


@pytest.mark.asyncio
async def test_await_in_context_propagates_cancellation_and_close_in_same_context():
    """Cancelling an ``await_in_context`` wait unwinds the inner generator in ``ctx``."""
    import contextvars

    from serving.stream import await_in_context

    var: contextvars.ContextVar[str] = contextvars.ContextVar("test_sse6_cancel", default="unset")
    unwound: list[str] = []
    started = asyncio.Event()

    async def blocking_gen():
        tok = var.set("inner")
        try:
            started.set()
            await asyncio.Future()
            yield "never"
        finally:
            var.reset(tok)
            unwound.append(var.get())

    tok = var.set("stream-ctx")
    try:
        ctx = contextvars.copy_context()
    finally:
        var.reset(tok)

    it = aiter(blocking_gen())

    async def _pull():
        return await await_in_context(it.__anext__(), ctx)

    task = asyncio.create_task(_pull())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert unwound == ["stream-ctx"]


@pytest.mark.asyncio
async def test_start_in_context_sync_and_async_paths():
    """``start_in_context`` returns synchronously with zero tasks when ready, else a task in ``ctx``."""
    import contextvars

    from serving.stream import start_in_context

    var: contextvars.ContextVar[str] = contextvars.ContextVar("test_sse6_start", default="unset")
    gate = asyncio.Event()

    async def immediate():
        return var.get()

    async def suspended():
        first = var.get()
        await gate.wait()
        return f"{first}:{var.get()}"

    tok = var.set("captured")
    try:
        ctx = contextvars.copy_context()
    finally:
        var.reset(tok)

    done, value = start_in_context(immediate(), ctx)
    assert done is True
    assert value == "captured"

    done2, task = start_in_context(suspended(), ctx)
    assert done2 is False
    assert isinstance(task, asyncio.Task)
    gate.set()
    assert await task == "captured:captured"
