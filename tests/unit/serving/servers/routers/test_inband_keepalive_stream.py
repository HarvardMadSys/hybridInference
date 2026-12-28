"""End-to-end real ``aiohttp.StreamReader`` tests for SSE-6 single-task Phase B."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import pytest
from aiohttp.base_protocol import BaseProtocol

from serving.adapters.anthropic_translator import stream_messages_from_chat
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.http import AsyncHTTPClient
from serving.servers.routers import completions_stream
from serving.servers.routers.completions import ChatStream
from serving.stream import _INBAND_KEEPALIVE, STREAM_KEEPALIVE_TICK, InBandKeepaliveState
from tests.fixtures.completions import _make_session


class _ReaderResponse:
    """Minimal aiohttp response context manager backed by a real ``aiohttp.StreamReader``."""

    def __init__(self, reader: aiohttp.StreamReader, status: int = 200) -> None:
        self.status = status
        self.content = reader
        self.closed = False

    async def __aenter__(self) -> _ReaderResponse:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.closed = True


class _FakeSession:
    def __init__(self, resp: _ReaderResponse) -> None:
        self._resp = resp

    def post(self, url: str, json: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        return self._resp


def _make_reader(loop: asyncio.AbstractEventLoop) -> aiohttp.StreamReader:
    protocol = BaseProtocol(loop)
    protocol.connection_made(MagicMock())
    return aiohttp.StreamReader(protocol, limit=2**16, loop=loop)


def _make_chat_stream(session: Any, upstream: Any, *, lease: Any = None) -> ChatStream:
    return ChatStream(
        session=session,
        adapter_chunks=upstream,
        buffered=False,
        request_id="req-inband",
        model="demo-model",
        request_headers={},
        provider_header=None,
        bundle_lease=lease,
    )


def _sse_chunk(
    content: str | None = None,
    *,
    finish_reason: str | None = None,
    extra: dict[str, Any] | None = None,
) -> bytes:
    delta: dict[str, Any] = {} if content is None else {"content": content}
    obj: dict[str, Any] = {
        "id": "upstream-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "demo-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if extra:
        obj.update(extra)
    return f"data: {json.dumps(obj)}\n\n".encode()


def _make_adapter(reader: aiohttp.StreamReader) -> tuple[OpenAICompatAdapter, _ReaderResponse]:
    resp = _ReaderResponse(reader)
    http = AsyncHTTPClient()

    async def _ensure_session() -> _FakeSession:
        return _FakeSession(resp)

    http._ensure_session = _ensure_session  # type: ignore[method-assign]
    cfg = ModelConfig(
        id="demo-model",
        name="Demo Model",
        provider="openai",
        base_url="https://api.example.test/v1",
        provider_model_id="demo-model",
        api_key="test-key",
        processor="default",
    )
    adapter = OpenAICompatAdapter(cfg)
    adapter.http = http
    return adapter, resp


@pytest.mark.asyncio
async def test_chat_single_task_phase_b_bypasses_pump_stream_and_preserves_wire_bytes(
    monkeypatch: pytest.MonkeyPatch,
):
    """Real ``aiohttp.StreamReader`` activates Phase B single-task streaming without ``pump_stream``."""
    loop = asyncio.get_running_loop()
    reader = _make_reader(loop)
    adapter, resp = _make_adapter(reader)

    def _forbid_pump(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("pump_stream must not run on real aiohttp.StreamReader Phase B")

    monkeypatch.setattr(completions_stream, "pump_stream", _forbid_pump)

    # Frame 1 (Phase A), Frame 2 (fused Phase B fast path), Frame 3 (5-key chunk with
    # extra system_fingerprint & missing id — must NOT be stripped by fused fast path),
    # Frame 4 (finish), [DONE].
    reader.feed_data(_sse_chunk("Hello"))
    reader.feed_data(_sse_chunk(" world"))
    five_key_extra = {
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "demo-model",
        "system_fingerprint": "fp_keep_me",
        "choices": [{"index": 0, "delta": {"content": "!"}, "finish_reason": None}],
    }
    reader.feed_data(f"data: {json.dumps(five_key_extra)}\n\n".encode())
    reader.feed_data(_sse_chunk(None, finish_reason="stop"))
    reader.feed_data(b"data: [DONE]\n\n")
    reader.feed_eof()

    session = _make_session()
    upstream = adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    lease = MagicMock()
    chat_stream = _make_chat_stream(session, upstream, lease=lease)

    await chat_stream.prime()
    frames = [frame async for frame in chat_stream.wire_frames()]

    assert resp.closed is True
    lease.release.assert_called_once()
    assert all(type(f) is bytes for f in frames)
    assert frames[-1] == b"data: [DONE]\n\n"

    parsed = [json.loads(f[len(b"data: ") : -2]) for f in frames if f.startswith(b"data: {")]
    # Role commit + 4 upstream chunks.
    assert parsed[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert parsed[1]["choices"][0]["delta"] == {"content": "Hello"}
    assert parsed[2]["choices"][0]["delta"] == {"content": " world"}
    # Exact spaced-JSON wire format on fused Phase B frame.
    assert b'{"id": "' in frames[2]
    assert b'"delta": {"content": " world"}' in frames[2]
    # OpenAICompatAdapter normalizes to the strict 5-key schema (strips non-allowlist keys).
    assert "system_fingerprint" not in parsed[3]
    assert parsed[3]["id"] == parsed[0]["id"]
    assert parsed[3]["choices"][0]["delta"] == {"content": "!"}
    assert parsed[4]["choices"][0]["finish_reason"] == "stop"
    assert session._final_text == "Hello world!"
    assert session._ttft.ttft_ms is not None


@pytest.mark.asyncio
async def test_chat_inband_keepalive_preserves_upstream_socket_and_resumes_tokens(
    monkeypatch: pytest.MonkeyPatch,
):
    """Mid-stream pause emits ``: keepalive`` in-band without closing the upstream reader."""
    loop = asyncio.get_running_loop()
    reader = _make_reader(loop)
    adapter, resp = _make_adapter(reader)

    def _forbid_pump(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("pump_stream must not run on real aiohttp.StreamReader Phase B")

    monkeypatch.setattr(completions_stream, "pump_stream", _forbid_pump)
    monkeypatch.setattr(completions_stream, "_KEEPALIVE_INTERVAL", 0.04)
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "2.0")

    async def _feeder() -> None:
        reader.feed_data(_sse_chunk("First"))
        await asyncio.sleep(0.11)
        assert resp.closed is False, "upstream reader must stay open across keepalive ticks"
        reader.feed_data(_sse_chunk(" Second"))
        reader.feed_data(_sse_chunk(None, finish_reason="stop"))
        reader.feed_data(b"data: [DONE]\n\n")
        reader.feed_eof()

    feeder_task = asyncio.create_task(_feeder())
    try:
        session = _make_session()
        upstream = adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
        chat_stream = _make_chat_stream(session, upstream)
        await chat_stream.prime()
        frames = [frame async for frame in chat_stream.wire_frames()]
    finally:
        await feeder_task

    keepalives = [f for f in frames if f == b": keepalive\n\n"]
    assert len(keepalives) >= 1
    assert session._final_text == "First Second"
    assert frames[-1] == b"data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_chat_inband_idle_timeout_fires_after_keepalive_ticks(
    monkeypatch: pytest.MonkeyPatch,
):
    """Mid-stream stall beyond ``STREAM_IDLE_TIMEOUT_SECONDS`` emits keepalive then idle error."""
    loop = asyncio.get_running_loop()
    reader = _make_reader(loop)
    adapter, resp = _make_adapter(reader)

    def _forbid_pump(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("pump_stream must not run on real aiohttp.StreamReader Phase B")

    monkeypatch.setattr(completions_stream, "pump_stream", _forbid_pump)
    monkeypatch.setattr(completions_stream, "_KEEPALIVE_INTERVAL", 0.03)
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "0.09")

    reader.feed_data(_sse_chunk("Start"))

    session = _make_session()
    upstream = adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    chat_stream = _make_chat_stream(session, upstream)
    await chat_stream.prime()
    frames = await asyncio.wait_for(_collect(chat_stream.wire_frames()), timeout=2.0)

    assert resp.closed is True
    assert any(f == b": keepalive\n\n" for f in frames)
    error_frames = [
        json.loads(f[len(b"data: ") : -2])
        for f in frames
        if f.startswith(b"data: {") and "error" in json.loads(f[len(b"data: ") : -2])
    ]
    assert len(error_frames) == 1
    assert error_frames[0]["error"]["type"] == "server_error"
    assert error_frames[0]["error"]["code"] == 500


@pytest.mark.asyncio
async def test_chat_phase_b_client_disconnect_closes_upstream_and_bills_cancelled(
    monkeypatch: pytest.MonkeyPatch,
):
    """Closing ``ChatStream.wire_frames()`` during Phase B closes upstream and records 499."""
    loop = asyncio.get_running_loop()
    reader = _make_reader(loop)
    adapter, resp = _make_adapter(reader)

    def _forbid_pump(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("pump_stream must not run on real aiohttp.StreamReader Phase B")

    monkeypatch.setattr(completions_stream, "pump_stream", _forbid_pump)
    reader.feed_data(_sse_chunk("Partial"))

    completions_logger = MagicMock()
    session = _make_session(completions_logger=completions_logger)
    upstream = adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    lease = MagicMock()
    chat_stream = _make_chat_stream(session, upstream, lease=lease)
    await chat_stream.prime()

    wire_iter = chat_stream.wire_frames()
    first = await wire_iter.__anext__()
    second = await wire_iter.__anext__()
    assert first.startswith(b"data: {")
    assert b"Partial" in second

    # Now upstream is blocked on readany() in Phase B; disconnect client via aclose().
    await wire_iter.aclose()

    assert resp.closed is True
    lease.release.assert_called_once()
    assert session._final_text == "Partial"
    completions_logger.schedule_log.assert_called_once()
    logged_entry = completions_logger.schedule_log.call_args.args[1]
    assert logged_entry["status_code"] == 499


@pytest.mark.asyncio
async def test_stream_post_allow_keepalive_ticks_false_never_emits_sentinel():
    """Callers that do not opt in (e.g. claude/gemini adapters) never see ``STREAM_KEEPALIVE_TICK``."""
    loop = asyncio.get_running_loop()
    reader = _make_reader(loop)
    resp = _ReaderResponse(reader)
    http = AsyncHTTPClient()

    async def _ensure_session() -> _FakeSession:
        return _FakeSession(resp)

    http._ensure_session = _ensure_session  # type: ignore[method-assign]

    state = InBandKeepaliveState(interval=0.02)
    state.armed = True
    tok = _INBAND_KEEPALIVE.set(state)
    try:

        async def _feed() -> None:
            reader.feed_data(b"data: hello\n\n")
            await asyncio.sleep(0.06)
            assert state.active_readers == 0
            reader.feed_data(b"data: [DONE]\n\n")
            reader.feed_eof()

        feeder = asyncio.create_task(_feed())
        items: list[Any] = []
        try:
            async for item in http.stream_post(
                "https://api.example.test/v1/stream",
                json={},
                headers={},
                allow_keepalive_ticks=False,
            ):
                items.append(item)
        finally:
            await feeder
    finally:
        _INBAND_KEEPALIVE.reset(tok)

    assert STREAM_KEEPALIVE_TICK not in items
    assert items == ["data: hello", "data: [DONE]"]


@pytest.mark.asyncio
async def test_anthropic_messages_translated_single_task_phase_b_and_keepalive(
    monkeypatch: pytest.MonkeyPatch,
):
    """Translated ``/v1/messages`` streams forward ``STREAM_KEEPALIVE_TICK`` across Phase B."""
    loop = asyncio.get_running_loop()
    reader = _make_reader(loop)
    adapter, resp = _make_adapter(reader)

    state = InBandKeepaliveState(interval=0.03)
    tok = _INBAND_KEEPALIVE.set(state)
    try:

        async def _feed() -> None:
            reader.feed_data(_sse_chunk("Hi"))
            await asyncio.sleep(0.08)
            assert resp.closed is False
            reader.feed_data(_sse_chunk(" there"))
            reader.feed_data(_sse_chunk(None, finish_reason="stop"))
            reader.feed_data(b"data: [DONE]\n\n")
            reader.feed_eof()

        feeder = asyncio.create_task(_feed())
        chat_src = adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
        translated = stream_messages_from_chat(
            chat_src,
            {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
            [{"role": "user", "content": "hi"}],
            {},
            {},
            prepared_events=True,
        )
        events: list[Any] = []
        try:
            async for item in translated:
                if not events:
                    assert state.active_readers == 1
                    state.armed = True
                events.append(item)
        finally:
            await feeder
    finally:
        _INBAND_KEEPALIVE.reset(tok)

    assert resp.closed is True
    assert state.active_readers == 0
    assert any(ev is STREAM_KEEPALIVE_TICK for ev in events)
    wire_bytes = b"".join(
        ev.wire_bytes if hasattr(ev, "wire_bytes") else ev
        for ev in events
        if ev is not STREAM_KEEPALIVE_TICK
    )
    assert b"event: message_start" in wire_bytes
    assert b"Hi" in wire_bytes
    assert b" there" in wire_bytes
    assert b"event: message_stop" in wire_bytes


async def _collect(it: Any) -> list[bytes]:
    return [chunk async for chunk in it]


@pytest.mark.asyncio
async def test_stream_session_fused_phase_b_preserves_extra_keys_without_id(
    monkeypatch: pytest.MonkeyPatch,
):
    """Fused Phase B path requires all 5 exact keys including ``id`` so extra keys survive."""

    def _forbid_pump(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("pump_stream must not run when active_readers > 0")

    monkeypatch.setattr(completions_stream, "pump_stream", _forbid_pump)

    async def _custom_source() -> Any:
        state = _INBAND_KEEPALIVE.get()
        assert state is not None
        state.active_readers += 1
        try:
            yield {
                "id": "u1",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": "demo-model",
                "choices": [{"index": 0, "delta": {"content": "A"}, "finish_reason": None}],
            }
            yield {
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": "demo-model",
                "system_fingerprint": "fp_preserve",
                "choices": [{"index": 0, "delta": {"content": "B"}, "finish_reason": None}],
            }
            yield "data: [DONE]"
        finally:
            state.active_readers -= 1

    session = _make_session()
    chat_stream = _make_chat_stream(session, _custom_source())
    await chat_stream.prime()
    frames = [frame async for frame in chat_stream.wire_frames()]
    parsed = [json.loads(f[len(b"data: ") : -2]) for f in frames if f.startswith(b"data: {")]
    assert parsed[2]["system_fingerprint"] == "fp_preserve"
    assert parsed[2]["id"] == parsed[0]["id"]
    assert session._final_text == "AB"


@pytest.mark.asyncio
async def test_openai_compat_inlined_fast_path_preserves_fallback_usage_and_provider():
    """Inlined plain-text delta fast path preserves fallback token accounting and upstream provider."""
    loop = asyncio.get_running_loop()
    reader = _make_reader(loop)
    adapter, resp = _make_adapter(reader)
    observed_providers: list[str | None] = []

    def _capture_augment(routing: dict[str, Any], *, upstream_provider: str | None = None) -> None:
        observed_providers.append(upstream_provider)
        if upstream_provider:
            routing["upstream_provider"] = upstream_provider

    adapter._augment_routing = _capture_augment  # type: ignore[method-assign]

    # Chunk 1: first token (slow path, sets saw_output=True)
    # Chunk 2: carries "provider": "DeepInfra" + 480 chars (must NOT bypass provider extraction)
    # Chunk 3: plain 5-key delta + 400 chars (hits inlined fast path — must append to content_text!)
    # No upstream usage block: forces _build_fallback_usage over all accumulated text.
    reader.feed_data(_sse_chunk("First "))
    reader.feed_data(_sse_chunk("a" * 480, extra={"provider": "DeepInfra"}))
    reader.feed_data(_sse_chunk("b" * 400))
    reader.feed_data(_sse_chunk(None, finish_reason="stop"))
    reader.feed_data(b"data: [DONE]\n\n")
    reader.feed_eof()

    chunks = [
        chunk async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]
    assert resp.closed is True
    dict_chunks = [c for c in chunks if isinstance(c, dict)]
    final_chunk = dict_chunks[-1]
    assert observed_providers == ["DeepInfra"]
    assert final_chunk["_routing"]["upstream_provider"] == "DeepInfra"
    # 886 chars of text must yield realistic fallback completion_tokens (not 2 from "First " alone).
    completion_tokens = final_chunk["usage"]["completion_tokens"]
    expected = adapter._build_fallback_usage(
        messages=[{"role": "user", "content": "hi"}],
        total_content="First " + ("a" * 480) + ("b" * 400),
        prompt_tokens_override=None,
        tool_text="",
    )["completion_tokens"]
    assert completion_tokens == expected
    assert completion_tokens > 100


@pytest.mark.unit
def test_routers_treat_stream_keepalive_tick_as_non_content_and_invisible():
    """Routers must never treat ``STREAM_KEEPALIVE_TICK`` as content or client-visible."""
    from routing.hybrid_stream_frames import is_client_visible
    from routing.streaming import has_non_empty_content

    assert has_non_empty_content(STREAM_KEEPALIVE_TICK) is False
    assert is_client_visible(STREAM_KEEPALIVE_TICK) is False


@pytest.mark.asyncio
async def test_http_stream_post_comments_do_not_suppress_keepalive_or_stretch_read_timeout():
    """Periodic upstream SSE comments must neither suppress keepalive ticks nor stretch idle timeout."""
    import time

    loop = asyncio.get_running_loop()
    reader = _make_reader(loop)
    resp = _ReaderResponse(reader)
    http = AsyncHTTPClient()

    async def _ensure_session() -> _FakeSession:
        return _FakeSession(resp)

    http._ensure_session = _ensure_session  # type: ignore[method-assign]

    state = InBandKeepaliveState(interval=0.10)
    tok = _INBAND_KEEPALIVE.set(state)
    ticks = 0
    started = 0.0
    timed_out_at = 0.0
    try:

        async def _feed_comments() -> None:
            reader.feed_data(b'data: {"ok":1}\n\n')
            for _ in range(10):
                await asyncio.sleep(0.06)
                if resp.closed:
                    return
                reader.feed_data(b": OPENROUTER PROCESSING\n\n")

        feeder = asyncio.create_task(_feed_comments())
        try:
            with pytest.raises(TimeoutError):
                async for item in http.stream_post(
                    "https://api.example.test/v1/stream",
                    json={},
                    headers={},
                    sse_payload_only=True,
                    read_timeout=0.25,
                    allow_keepalive_ticks=True,
                ):
                    if item == '{"ok":1}':
                        state.armed = True
                        started = time.monotonic()
                    elif item is STREAM_KEEPALIVE_TICK:
                        ticks += 1
            timed_out_at = time.monotonic() - started
        finally:
            feeder.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await feeder
    finally:
        _INBAND_KEEPALIVE.reset(tok)

    assert ticks >= 2, f"expected >=2 keepalive ticks under comments, got {ticks}"
    assert 0.22 <= timed_out_at <= 0.30, f"read_timeout stretched to {timed_out_at:.3f}s"


@pytest.mark.asyncio
async def test_close_source_in_context_shields_direct_task_cancel_and_honors_force_ev():
    """``close_source_in_context`` shields direct ``Task.cancel()`` and honors ``force_ev``."""
    import contextvars

    from serving.servers.streaming_response import close_source_in_context

    # Part 1: direct Task.cancel() while force_ev is unset shields cleanup and re-raises cancel.
    force_ev = asyncio.Event()
    started = asyncio.Event()
    allow_finish = asyncio.Event()
    events: list[str] = []

    class _ManagedSource:
        def shutdown_force_close_event(self) -> asyncio.Event:
            return force_ev

        def enter_reader_close(self) -> None:
            events.append("enter")

        def exit_reader_close(self) -> None:
            events.append("exit")

        async def aclose(self) -> None:
            started.set()
            await allow_finish.wait()
            events.append("closed")

    ctx = contextvars.copy_context()
    src = _ManagedSource()
    task = asyncio.create_task(close_source_in_context(src, ctx, exhausted=False))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0.02)
    assert not task.done(), "direct Task.cancel() must not abort shielded close before completion"
    allow_finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["enter", "closed", "exit"]

    # Part 2: setting force_ev immediately cuts short a wedged aclose().
    force_ev2 = asyncio.Event()
    started2 = asyncio.Event()
    events2: list[str] = []

    class _WedgedSource:
        def shutdown_force_close_event(self) -> asyncio.Event:
            return force_ev2

        def enter_reader_close(self) -> None:
            events2.append("enter")

        def exit_reader_close(self) -> None:
            events2.append("exit")

        async def aclose(self) -> None:
            started2.set()
            await asyncio.Future()

    task2 = asyncio.create_task(close_source_in_context(_WedgedSource(), ctx, exhausted=False))
    await started2.wait()
    force_ev2.set()
    await asyncio.wait_for(task2, timeout=1.0)
    assert events2 == ["enter", "exit"]


@pytest.mark.asyncio
async def test_custom_async_iterable_closes_returned_iterator_in_phase_b(
    monkeypatch: pytest.MonkeyPatch,
):
    """Custom ``AsyncIterable`` whose ``__aiter__`` returns a distinct iterator closes that iterator."""

    def _forbid_pump(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("pump_stream must not run when active_readers > 0")

    monkeypatch.setattr(completions_stream, "pump_stream", _forbid_pump)
    iterator_closed = False

    class _DistinctIter:
        def __init__(self) -> None:
            self._step = 0

        def __aiter__(self) -> _DistinctIter:
            return self

        async def __anext__(self) -> Any:
            state = _INBAND_KEEPALIVE.get()
            assert state is not None
            if self._step == 0:
                self._step = 1
                state.active_readers += 1
                return {
                    "id": "u1",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": "demo-model",
                    "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}],
                }
            await asyncio.Future()

        async def aclose(self) -> None:
            nonlocal iterator_closed
            iterator_closed = True
            state = _INBAND_KEEPALIVE.get()
            if state is not None and state.active_readers > 0:
                state.active_readers -= 1

    class _WrapperIterable:
        def __aiter__(self) -> _DistinctIter:
            return _DistinctIter()

    session = _make_session()
    chat_stream = _make_chat_stream(session, _WrapperIterable())
    await chat_stream.prime()
    wire_iter = chat_stream.wire_frames()
    await wire_iter.__anext__()
    await wire_iter.__anext__()
    await wire_iter.aclose()
    assert iterator_closed is True


class _EngineWaitAdapter:
    """Minimal slow-primary / backup adapter for ``FixedRouter`` first-token offload tests."""

    def __init__(
        self,
        provider: str,
        *,
        route_id: str | None = None,
        answered: bool = False,
        prelude: bool = True,
        started_event: asyncio.Event | None = None,
    ) -> None:
        from serving.adapters.base import BaseAdapter

        class _Impl(BaseAdapter):
            def __init__(self, outer: _EngineWaitAdapter) -> None:
                super().__init__(
                    ModelConfig(
                        id="m",
                        name="m",
                        provider=provider,
                        base_url="http://localhost:8000/v1",
                        provider_model_id="m",
                        endpoint_id=f"m:{provider}-api",
                        route_metadata={"route_id": route_id} if route_id else {},
                    )
                )
                self._outer = outer

            async def chat_completion(
                self, messages: list[dict[str, Any]], **params: Any
            ) -> dict[str, Any]:
                raise NotImplementedError

            async def stream_chat_completion(
                self, messages: list[dict[str, Any]], **params: Any
            ) -> Any:
                from serving.adapters.upstream_limiter import upstream_slot

                self._outer.calls += 1
                if self._outer.started_event is not None:
                    self._outer.started_event.set()
                async with upstream_slot(
                    self.config.provider, "shared-key", base_url=self.config.base_url
                ):
                    try:
                        if self._outer.prelude:
                            yield {
                                "id": "chatcmpl-prelude",
                                "object": "chat.completion.chunk",
                                "created": 1700000000,
                                "model": "m",
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"role": "assistant"},
                                        "finish_reason": None,
                                    }
                                ],
                            }
                        await self._outer.gate.wait()
                    except (asyncio.CancelledError, GeneratorExit):
                        self._outer.cancelled += 1
                        raise
                    yield {
                        "id": "chatcmpl-tok",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": "m",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": self.config.provider},
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield "data: [DONE]"

        self.gate = asyncio.Event()
        if answered:
            self.gate.set()
        self.prelude = prelude
        self.started_event = started_event
        self.calls = 0
        self.cancelled = 0
        self.adapter = _Impl(self)


def _make_offload_router(routes: list[tuple[Any, float]], *, wait_seconds: float) -> Any:
    from routing.offload import OffloadPolicy
    from routing.routers import FixedRouter

    class _Policies:
        def get_offload_policy(self, model_id: str) -> OffloadPolicy | None:
            return (
                OffloadPolicy(route_id="offload", wait_seconds=wait_seconds)
                if model_id == "m"
                else None
            )

    router = FixedRouter(offload_policy_resolver=_Policies())
    router.register_route("m", routes)
    return router


@pytest.mark.asyncio
@pytest.mark.parametrize("use_wire_frames", [False, True])
async def test_fixed_router_first_token_timeout_offloads_cleanly_through_chat_stream(
    monkeypatch: pytest.MonkeyPatch,
    use_wire_frames: bool,
):
    """Phase A child task binds ``FirstTokenWatch`` to the child task so slow primary offloads cleanly."""
    import random

    from serving.adapters.upstream_limiter import (
        UpstreamConcurrencyLimiter,
        reset_upstream_limiter,
    )

    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=8, max_limit=8, acquire_timeout=10.0)
    )
    monkeypatch.setattr(random, "random", lambda: 0.0)
    try:
        primary = _EngineWaitAdapter("engine")
        backup = _EngineWaitAdapter("reserved", route_id="offload", answered=True)
        router = _make_offload_router(
            [(primary.adapter, 1.0), (backup.adapter, 1.0)], wait_seconds=0.03
        )
        source = router.stream_chat_completion("m", [{"role": "user", "content": "hi"}])
        session = _make_session()
        chat_stream = ChatStream(
            session=session,
            adapter_chunks=source,
            buffered=False,
            request_id="req-offload",
            model="m",
            request_headers={},
            provider_header=None,
        )
        async with asyncio.timeout(2.0):
            await chat_stream.prime()
            it = chat_stream.wire_frames() if use_wire_frames else chat_stream.frames()
            frames = [x async for x in it]

        assert primary.calls == 1
        assert primary.cancelled == 1
        assert backup.calls == 1
        assert session._final_text == "reserved"
        assert len(frames) >= 2
    finally:
        reset_upstream_limiter()


@pytest.mark.asyncio
async def test_fixed_router_client_cancellation_during_phase_a_and_phase_b(
    monkeypatch: pytest.MonkeyPatch,
):
    """Client cancellation during Phase A or Phase B tears down upstream cleanly with 499 and zero leaks."""
    import random

    from serving.adapters.upstream_limiter import (
        UpstreamConcurrencyLimiter,
        reset_upstream_limiter,
    )

    limiter = UpstreamConcurrencyLimiter(initial_limit=8, max_limit=8, acquire_timeout=10.0)
    reset_upstream_limiter(limiter)
    monkeypatch.setattr(random, "random", lambda: 0.0)
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
    try:
        # Part 1: Client cancels during Phase A (pre-first-token wait).
        primary_started = asyncio.Event()
        primary = _EngineWaitAdapter("engine", started_event=primary_started)
        backup = _EngineWaitAdapter("reserved", route_id="offload", answered=True)
        router = _make_offload_router(
            [(primary.adapter, 1.0), (backup.adapter, 1.0)], wait_seconds=5.0
        )
        completions_logger = MagicMock()
        session = _make_session(completions_logger=completions_logger)
        source = router.stream_chat_completion("m", [{"role": "user", "content": "hi"}])
        chat_stream = ChatStream(
            session=session,
            adapter_chunks=source,
            buffered=False,
            request_id="req-cancel-a",
            model="m",
            request_headers={},
            provider_header=None,
        )
        prime_task = asyncio.create_task(chat_stream.prime())
        await asyncio.wait_for(primary_started.wait(), timeout=1.0)
        await asyncio.sleep(0.01)
        prime_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await prime_task

        assert primary.calls == 1
        assert primary.cancelled == 1
        assert backup.calls == 0
        completions_logger.schedule_log.assert_called_once()
        assert completions_logger.schedule_log.call_args.args[1]["status_code"] == 499

        # Part 2: Client cancels via Task.cancel() during Phase B on real FixedRouter + StreamReader.
        reader = _make_reader(loop)
        adapter, resp = _make_adapter(reader)
        reader.feed_data(_sse_chunk("First"))
        router_b = _make_offload_router([(adapter, 1.0)], wait_seconds=5.0)
        logger_b = MagicMock()
        session_b = _make_session(completions_logger=logger_b)
        source_b = router_b.stream_chat_completion("m", [{"role": "user", "content": "hi"}])
        chat_b = ChatStream(
            session=session_b,
            adapter_chunks=source_b,
            buffered=False,
            request_id="req-cancel-b",
            model="m",
            request_headers={},
            provider_header=None,
        )
        await chat_b.prime()
        wire_iter = chat_b.wire_frames()
        await wire_iter.__anext__()
        await wire_iter.__anext__()

        pull_task = asyncio.create_task(wire_iter.__anext__())
        await asyncio.sleep(0.02)
        pull_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pull_task
        await wire_iter.aclose()

        assert resp.closed is True
        assert session_b._final_text == "First"
        logger_b.schedule_log.assert_called_once()
        assert logger_b.schedule_log.call_args.args[1]["status_code"] == 499
        assert unhandled == []
    finally:
        loop.set_exception_handler(prev_handler)
        reset_upstream_limiter()


@pytest.mark.asyncio
async def test_fixed_router_timeout_offload_race_with_simultaneous_client_cancellation(
    monkeypatch: pytest.MonkeyPatch,
):
    """Simultaneous client cancel during ``FixedRouter`` offload leaves zero leaked tasks or exceptions."""
    import random

    from serving.adapters.upstream_limiter import (
        UpstreamConcurrencyLimiter,
        reset_upstream_limiter,
    )

    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=8, max_limit=8, acquire_timeout=10.0)
    )
    monkeypatch.setattr(random, "random", lambda: 0.0)
    loop = asyncio.get_running_loop()
    unhandled: list[dict[str, Any]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
    try:
        # Case 1: Deterministic race — cancel immediately after primary times out and backup starts.
        backup_started = asyncio.Event()
        primary = _EngineWaitAdapter("engine")
        backup = _EngineWaitAdapter(
            "reserved",
            route_id="offload",
            answered=False,
            prelude=False,
            started_event=backup_started,
        )
        router = _make_offload_router(
            [(primary.adapter, 1.0), (backup.adapter, 1.0)], wait_seconds=0.025
        )
        session = _make_session()
        source = router.stream_chat_completion("m", [{"role": "user", "content": "hi"}])
        chat_stream = ChatStream(
            session=session,
            adapter_chunks=source,
            buffered=False,
            request_id="req-race-det",
            model="m",
            request_headers={},
            provider_header=None,
        )
        task = asyncio.create_task(chat_stream.prime())
        await asyncio.wait_for(backup_started.wait(), timeout=1.0)
        await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await chat_stream.aclose()

        assert primary.calls == 1
        assert primary.cancelled == 1
        assert backup.calls == 1
        assert backup.cancelled == 1

        # Case 2: Boundary timing sweep right across the 0.025s offload threshold.
        for delay in (0.020, 0.025, 0.030):
            p2 = _EngineWaitAdapter("engine")
            b2 = _EngineWaitAdapter("reserved", route_id="offload", answered=False, prelude=False)
            r2 = _make_offload_router([(p2.adapter, 1.0), (b2.adapter, 1.0)], wait_seconds=0.025)
            s2 = _make_session()
            cs2 = ChatStream(
                session=s2,
                adapter_chunks=r2.stream_chat_completion("m", [{"role": "user", "content": "hi"}]),
                buffered=False,
                request_id=f"req-race-{delay}",
                model="m",
                request_headers={},
                provider_header=None,
            )
            t2 = asyncio.create_task(cs2.prime())
            await asyncio.sleep(delay)
            t2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t2
            await cs2.aclose()
            assert p2.cancelled == p2.calls
            assert b2.cancelled == b2.calls

        # Case 3: Backup emits a prelude chunk right as prime() completes, then client leaves
        # before body iteration (unstarted primed stream closed via ChatStream.aclose()).
        p3 = _EngineWaitAdapter("engine")
        b3 = _EngineWaitAdapter("reserved", route_id="offload", answered=False, prelude=True)
        r3 = _make_offload_router([(p3.adapter, 1.0), (b3.adapter, 1.0)], wait_seconds=0.025)
        s3 = _make_session()
        cs3 = ChatStream(
            session=s3,
            adapter_chunks=r3.stream_chat_completion("m", [{"role": "user", "content": "hi"}]),
            buffered=False,
            request_id="req-race-unstarted-aclose",
            model="m",
            request_headers={},
            provider_header=None,
        )
        await asyncio.wait_for(cs3.prime(), timeout=1.0)
        await cs3.aclose()
        assert p3.calls == 1
        assert p3.cancelled == 1
        assert b3.calls == 1
        assert b3.cancelled == 1

        # Let any scheduled callbacks settle and verify zero unhandled task exceptions.
        await asyncio.sleep(0.02)
        assert unhandled == []
    finally:
        loop.set_exception_handler(prev_handler)
        reset_upstream_limiter()
