"""SSE stream formatting helpers shared across adapters.

These helpers generate OpenAI-compatible SSE chunks for streaming
chat completions. Keeping this logic in one place ensures adapters
emit consistent formats and minimizes duplication.

:func:`pump_stream` and :class:`StreamQueue` are the reader a streaming
response consumes its upstream through, shared by the surfaces that stream, and
:class:`StreamText` is how each layer keeps the text it relays.
"""

from __future__ import annotations

import asyncio
import io
import json
import time
import uuid
from collections import deque
from contextlib import nullcontext
from contextvars import Context, ContextVar
from typing import TYPE_CHECKING, Any

import msgspec

from serving.utils.logging import get_logger
from serving.utils.tokens import estimate_prompt_tokens, estimate_text_tokens

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

logger = get_logger(__name__)

#: One item on an internal OpenAI-shaped stream: a structured chunk dict, or a
#: non-JSON SSE control line such as :func:`done_sentinel` or a keepalive comment.
StreamChunk = dict[str, Any] | str

_RAW_BYTES_TYPES = (bytes, bytearray)
_CONTAINER_TYPES = (dict, list, tuple)


class StreamText:
    """Text that arrives a piece at a time, kept in one growing buffer.

    Adding a piece costs about its own length. It neither copies the text so
    far, as ``+=`` on a string held in an attribute, a closure or a dict does --
    quadratic over a stream -- nor keeps an object per piece, as a list of the
    pieces did: some 60 bytes for a token of four characters, fifteen times the
    text, in every layer that kept one. The text is built when it is read, and
    built again only once more has arrived.
    """

    __slots__ = ("_buffer", "_text")

    def __init__(self, text: str = "") -> None:
        """Start with *text*."""
        self._buffer = io.StringIO()
        self._buffer.write(text)
        self._text: str | None = text

    def append(self, piece: str) -> None:
        """Add *piece*; anything but a ``str`` raises ``TypeError``."""
        self._buffer.write(piece)
        if piece:
            self._text = None

    @property
    def text(self) -> str:
        """Everything added so far."""
        if self._text is None:
            self._text = self._buffer.getvalue()
        return self._text

    def __bool__(self) -> bool:
        """Whether any text has been added."""
        return self._buffer.tell() > 0


#: In-band keepalive sentinel yielded by ``AsyncHTTPClient.stream_post`` when an
#: ``aiohttp.StreamReader`` read hits the keepalive interval without closing the
#: upstream socket, enabling single-task Phase-B streaming without ``pump_stream``.
STREAM_KEEPALIVE_TICK: Any = object()


class InBandKeepaliveState:
    """Mutable per-stream handshake between streaming routers and ``AsyncHTTPClient``."""

    __slots__ = ("active_readers", "armed", "interval")

    def __init__(self, interval: float) -> None:
        """Initialize with *interval* seconds; ``armed`` flips True post-commit."""
        self.interval = interval
        self.armed = False
        self.active_readers = 0


_INBAND_KEEPALIVE: ContextVar[InBandKeepaliveState | None] = ContextVar(
    "_inband_keepalive", default=None
)


class _AwaitInContext:
    """Await an awaitable with every step executed inside one ``Context`` in the current task.

    Upstream streaming async generators (such as ``FixedRouter.stream_chat_completion``)
    hold ``ContextVar`` scopes across ``yield`` boundaries, so every ``__anext__()``
    and ``aclose()`` step must execute in the exact same ``contextvars.Context`` object
    that started the generator. Running steps through ``ctx.run`` keeps all steps on
    one ``Context`` without spawning a background reader task or ``StreamQueue``.
    """

    __slots__ = ("_awaitable", "_ctx")

    def __init__(self, awaitable: Any, ctx: Context) -> None:
        self._awaitable = awaitable
        self._ctx = ctx

    def __await__(self) -> Any:
        it = self._awaitable.__await__()
        send = it.send
        throw = it.throw
        run = self._ctx.run
        try:
            yielded = run(send, None)
        except StopIteration as stop:
            return stop.value
        while True:
            try:
                sent = yield yielded
            except GeneratorExit:
                run(it.close)
                raise
            except BaseException as exc:
                try:
                    yielded = run(throw, exc)
                except StopIteration as stop:
                    return stop.value
            else:
                try:
                    yielded = run(send, sent)
                except StopIteration as stop:
                    return stop.value


def await_in_context(awaitable: Any, ctx: Context) -> Any:
    """Return an awaitable that drives *awaitable* inside *ctx* on the current task."""
    return _AwaitInContext(awaitable, ctx)


class _ResumeIterAwaitable:
    """Awaitable that resumes an already-stepped coroutine iterator from its first yielded Future."""

    __slots__ = ("_first", "_it")

    def __init__(self, it: Any, first: Any) -> None:
        self._it = it
        self._first = first

    def __await__(self) -> Any:
        it = self._it
        send = it.send
        throw = it.throw
        yielded = self._first
        while True:
            try:
                sent = yield yielded
            except GeneratorExit:
                it.close()
                raise
            except BaseException as exc:
                try:
                    yielded = throw(exc)
                except StopIteration as stop:
                    return stop.value
            else:
                try:
                    yielded = send(sent)
                except StopIteration as stop:
                    return stop.value


async def _drive_resumed(it: Any, first: Any) -> Any:
    return await _ResumeIterAwaitable(it, first)


def start_in_context(awaitable: Any, ctx: Context) -> tuple[bool, Any]:
    """Step *awaitable* once synchronously inside *ctx*.

    Returns ``(True, result)`` when *awaitable* completed without suspending
    (zero task allocation, zero extra event-loop ticks), or ``(False, task)``
    with a task running the remainder inside *ctx* when it suspended on I/O.
    """
    it = awaitable.__await__()
    try:
        first = ctx.run(it.send, None)
    except StopIteration as stop:
        return True, stop.value
    return False, asyncio.create_task(_drive_resumed(it, first), context=ctx)


class PreparedSSEEvent:
    """An already-framed SSE event carrying parsed metadata for in-process accounting.

    Used between the in-process OpenAI-to-Anthropic stream translator and the
    ``/v1/messages`` router so the router updates its accumulator, TTFT, health,
    and prefill state directly without re-running ``SSEParser`` and ``json.loads``
    on bytes it just serialized.
    """

    __slots__ = ("delta_index", "delta_kind", "delta_text", "event_type", "payload", "wire_bytes")

    def __init__(
        self,
        event_type: str,
        payload: dict[str, Any] | None,
        wire_bytes: bytes,
        *,
        delta_index: int = -1,
        delta_kind: str = "",
        delta_text: str = "",
    ) -> None:
        """Store the SSE event type, parsed payload (or delta fields), and wire bytes."""
        self.event_type = event_type
        self.payload = payload
        self.wire_bytes = wire_bytes
        self.delta_index = delta_index
        self.delta_kind = delta_kind
        self.delta_text = delta_text


#: How far a stream's reader may run ahead of the response it feeds, in chunks
#: and in bytes of them. A client that stops reading then stops the reads from
#: the upstream as well, through TCP, instead of making the gateway buffer the
#: rest of a generation that may run for an hour.
STREAM_QUEUE_MAX_ITEMS = 256
STREAM_QUEUE_MAX_BYTES = 1 << 20


class StreamQueue(asyncio.Queue):
    """A queue of stream chunks, full at so many chunks or so many bytes of them.

    A chunk's size is its serialized wire length; anything else (an exception,
    an end marker) counts toward the item bound only. A chunk larger than the
    byte bound still goes in once the queue holds less than that, so a put
    never waits on a chunk that could not fit.

    To avoid re-serializing every steady-state frame, trailing items remain
    unmeasured until ``full()`` inspects a non-empty queue, where a cheap
    guaranteed upper bound screens them first. Exact :func:`stream_chunk_size`
    (stdlib ``json.dumps``) runs only when that upper bound reaches
    ``max_bytes``, keeping normal streaming free of duplicate JSON work while
    enforcing exact serialized byte limits under backpressure.
    """

    def __init__(
        self, *, max_items: int = STREAM_QUEUE_MAX_ITEMS, max_bytes: int = STREAM_QUEUE_MAX_BYTES
    ) -> None:
        """Bound the queue at *max_items* chunks or *max_bytes* bytes, whichever comes first."""
        super().__init__(maxsize=max_items)
        self._max_bytes = max_bytes
        self._bytes = 0
        # Prefix aligned 1-to-1 with the front of ``self._queue``: (byte_size, is_exact).
        self._sizes: deque[tuple[int, bool]] = deque()
        self._approx_count = 0

    def full(self) -> bool:
        """Whether a put has to wait for the consumer to take something."""
        if not self._queue:
            return False
        if super().full():
            return True
        if self._max_bytes <= 0:
            return True
        measured = len(self._sizes)
        if measured < len(self._queue):
            for idx in range(measured, len(self._queue)):
                item = self._queue[idx]
                if type(item) is PreparedSSEEvent:
                    size = len(item.wire_bytes)
                    self._sizes.append((size, True))
                    self._bytes += size
                elif isinstance(item, _RAW_BYTES_TYPES) or (
                    isinstance(item, str) and item.isascii()
                ):
                    size = len(item)
                    self._sizes.append((size, True))
                    self._bytes += size
                else:
                    bound = _stream_chunk_upper_bound(item)
                    self._sizes.append((bound, False))
                    self._bytes += bound
                    self._approx_count += 1
        if self._bytes >= self._max_bytes and self._approx_count > 0:
            refined: deque[tuple[int, bool]] = deque()
            exact_total = 0
            for item, (size, exact) in zip(self._queue, self._sizes, strict=True):
                if not exact:
                    size = stream_chunk_size(item)
                refined.append((size, True))
                exact_total += size
            self._sizes = refined
            self._bytes = exact_total
            self._approx_count = 0
        return self._bytes >= self._max_bytes

    def _put(self, item: Any) -> None:
        super()._put(item)

    def _get(self) -> Any:
        item = super()._get()
        if self._sizes:
            size, exact = self._sizes.popleft()
            self._bytes -= size
            if not exact:
                self._approx_count -= 1
        return item


def _json_scalar_upper_bound(val: object) -> int:
    """Return a guaranteed upper bound on ``len(json.dumps(val))`` for a scalar."""
    if isinstance(val, str):
        return (6 * len(val) + 2) if val.isascii() else (12 * len(val) + 2)
    if isinstance(val, bool) or val is None:
        return 5
    if isinstance(val, int):
        # log10(2) < 0.5, so (bit_length >> 1) + 2 bounds decimal digits + sign.
        return (val.bit_length() >> 1) + 2
    if isinstance(val, float):
        return 25
    if isinstance(val, _RAW_BYTES_TYPES):
        return len(val)
    return 12 * len(str(val)) + 2


def _stream_chunk_upper_bound(item: object) -> int:
    """Return a cheap, never-underestimating serialized byte upper bound for *item*.

    Never invokes ``json.dumps`` or UTF-8 encoding, so lone surrogates and
    integers beyond ``sys.get_int_max_str_digits()`` cannot raise.
    """
    item_type = type(item)
    if item_type is PreparedSSEEvent:
        return len(item.wire_bytes)  # type: ignore[attr-defined]
    if item_type is bytes:
        return len(item)  # type: ignore[arg-type]
    if isinstance(item, dict):
        # O(1) fast path for standard 5-key single-choice plain-text OpenAI delta chunks.
        if len(item) == 5:
            choices = item.get("choices")
            id_val = item.get("id")
            obj_val = item.get("object")
            created_val = item.get("created")
            model_val = item.get("model")
            if (
                type(choices) is list
                and len(choices) == 1
                and type(id_val) is str
                and type(obj_val) is str
                and type(model_val) is str
                and type(created_val) is int
            ):
                choice0 = choices[0]
                if type(choice0) is dict and len(choice0) == 3:
                    idx_val = choice0.get("index")
                    delta = choice0.get("delta")
                    if (
                        type(idx_val) is int
                        and type(delta) is dict
                        and len(delta) == 1
                        and "content" in delta
                        and "finish_reason" in choice0
                    ):
                        content = delta["content"]
                        fr = choice0["finish_reason"]
                        if type(content) is str and (fr is None or type(fr) is str):
                            # Fixed 125-byte key/syntax skeleton + 8-byte SSE wrapper + margin.
                            total = (
                                140
                                + ((6 if id_val.isascii() else 12) * len(id_val))
                                + ((6 if obj_val.isascii() else 12) * len(obj_val))
                                + ((6 if model_val.isascii() else 12) * len(model_val))
                                + ((6 if content.isascii() else 12) * len(content))
                                + (created_val.bit_length() >> 1)
                                + (idx_val.bit_length() >> 1)
                            )
                            if fr is not None:
                                total += (6 if fr.isascii() else 12) * len(fr) + 2
                            return total
        # 8 bytes for the "data: " prefix and "\n\n" SSE terminator.
        total = 8
        stack: list[object] = [item]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                total += 2 + 4 * len(cur)
                for key, val in cur.items():
                    total += _json_scalar_upper_bound(key) + 2
                    if isinstance(val, _CONTAINER_TYPES):
                        stack.append(val)
                    else:
                        total += _json_scalar_upper_bound(val)
            else:
                total += 2 + 2 * len(cur)  # type: ignore[arg-type]
                for val in cur:  # type: ignore[union-attr]
                    if isinstance(val, _CONTAINER_TYPES):
                        stack.append(val)
                    else:
                        total += _json_scalar_upper_bound(val)
        return total
    if isinstance(item, str):
        return len(item) if item.isascii() else 4 * len(item)
    if isinstance(item, _RAW_BYTES_TYPES):
        return len(item)
    return 0


def stream_chunk_size(item: object) -> int:
    r"""Return the exact serialized wire byte length of one stream item.

    Structured ``dict`` chunks match :func:`format_sse_frame` (``"data: "`` +
    ``json.dumps(item)`` + ``"\n\n"``), preserving exact byte accounting for
    ASCII JSON escapes, CJK/Emoji, mixed Unicode, lone surrogates, and long
    integers via Python's standard library JSON encoder.
    """
    if type(item) is PreparedSSEEvent:
        return len(item.wire_bytes)  # type: ignore[attr-defined]
    if isinstance(item, dict):
        try:
            return len(json.dumps(item)) + 8
        except (TypeError, ValueError, RecursionError):
            return _stream_chunk_upper_bound(item)
    if isinstance(item, str):
        return len(item) if item.isascii() else len(item.encode("utf-8", "surrogatepass"))
    if isinstance(item, _RAW_BYTES_TYPES):
        return len(item)
    return 0


_SSE_JSON_ENCODER = msgspec.json.Encoder()


def decode_sse_json(raw: str | bytes) -> Any:
    """Decode an upstream SSE JSON payload with ``msgspec``, keeping ``json.loads`` error semantics.

    Falls back to stdlib ``json.loads`` only when non-RFC ``NaN``/``Infinity`` tokens
    appear; raises ``json.JSONDecodeError`` on malformed input so callers keep
    identical exception handling.
    """
    try:
        return msgspec.json.decode(raw)
    except msgspec.DecodeError as err:
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else raw
        if "NaN" in text or "Infinity" in text:
            return json.loads(text)
        raise json.JSONDecodeError(str(err), text, 0) from err


def format_sse_frame(chunk: Any) -> Any:
    """Serialize a structured stream chunk dict to an SSE data line; pass other items through."""
    if isinstance(chunk, dict):
        return f"data: {json.dumps(chunk)}\n\n"
    return chunk


def encode_sse_json_bytes(obj: Any) -> bytes:
    """Serialize *obj* to UTF-8 JSON bytes via ``msgspec``, falling back to stdlib ``json.dumps``."""
    try:
        return _SSE_JSON_ENCODER.encode(obj)
    except (TypeError, ValueError, UnicodeEncodeError):
        return json.dumps(obj).encode("utf-8", "surrogatepass")


def format_sse_frame_bytes(chunk: Any) -> bytes:
    """Serialize a structured stream chunk dict directly to UTF-8 SSE bytes.

    Fast-paths standard single-choice plain-text/reasoning OpenAI delta dicts via
    ``msgspec`` string encoding with exact stdlib JSON spacing, falling back to
    ``json.dumps`` for lifecycle/usage/tool/custom shapes so wire bytes remain
    exact across all protocol surfaces.
    """
    if isinstance(chunk, dict):
        if len(chunk) == 5:
            choices = chunk.get("choices")
            id_val = chunk.get("id")
            obj_val = chunk.get("object")
            created_val = chunk.get("created")
            model_val = chunk.get("model")
            if (
                type(choices) is list
                and len(choices) == 1
                and type(id_val) is str
                and type(obj_val) is str
                and type(model_val) is str
                and type(created_val) is int
            ):
                choice0 = choices[0]
                if (
                    type(choice0) is dict
                    and len(choice0) == 3
                    and choice0.get("index") == 0
                    and type(choice0.get("index")) is int
                    and "finish_reason" in choice0
                ):
                    delta = choice0.get("delta")
                    fr = choice0["finish_reason"]
                    if type(delta) is dict and len(delta) == 1 and (fr is None or type(fr) is str):
                        if "content" in delta and type(delta["content"]) is str:
                            tail = (
                                b'}, "finish_reason": null}]}\n\n'
                                if fr is None
                                else b'}, "finish_reason": '
                                + encode_sse_json_bytes(fr)
                                + b"}]}\n\n"
                            )
                            return (
                                b'data: {"id": '
                                + encode_sse_json_bytes(id_val)
                                + b', "object": '
                                + encode_sse_json_bytes(obj_val)
                                + b', "created": '
                                + str(created_val).encode("ascii")
                                + b', "model": '
                                + encode_sse_json_bytes(model_val)
                                + b', "choices": [{"index": 0, "delta": {"content": '
                                + encode_sse_json_bytes(delta["content"])
                                + tail
                            )
                        if "reasoning_content" in delta and type(delta["reasoning_content"]) is str:
                            tail = (
                                b'}, "finish_reason": null}]}\n\n'
                                if fr is None
                                else b'}, "finish_reason": '
                                + encode_sse_json_bytes(fr)
                                + b"}]}\n\n"
                            )
                            return (
                                b'data: {"id": '
                                + encode_sse_json_bytes(id_val)
                                + b', "object": '
                                + encode_sse_json_bytes(obj_val)
                                + b', "created": '
                                + str(created_val).encode("ascii")
                                + b', "model": '
                                + encode_sse_json_bytes(model_val)
                                + b', "choices": [{"index": 0, "delta": {"reasoning_content": '
                                + encode_sse_json_bytes(delta["reasoning_content"])
                                + tail
                            )
        return f"data: {json.dumps(chunk)}\n\n".encode("utf-8", "surrogatepass")
    if isinstance(chunk, bytes):
        return chunk
    if isinstance(chunk, bytearray):
        return bytes(chunk)
    if isinstance(chunk, str):
        return chunk.encode("utf-8", "surrogatepass")
    return bytes(chunk)


class ReusableTimeout:
    """Reusable per-await deadline using lazy ``TimerHandle`` re-arming.

    Enter with a synchronous ``with timer.arm(delay):`` around each ``await``
    in a streaming loop and call :meth:`close` in ``finally``. Avoids
    allocating an ``asyncio.Timeout`` object and inserting/cancelling a
    ``TimerHandle`` in the event loop on every frame, while preserving exact
    per-await timeout, backpressure pause (clock dormant while yielded), and
    external-cancellation semantics.
    """

    __slots__ = (
        "_cancelling",
        "_deadline",
        "_expired",
        "_handle",
        "_handle_when",
        "_loop",
        "_task",
        "last_start",
    )

    def __init__(self) -> None:
        """Bind to the running event loop; no timer is armed until :meth:`arm`."""
        self._loop = asyncio.get_running_loop()
        self._task: asyncio.Task[Any] | None = None
        self._handle: asyncio.Handle | None = None
        self._handle_when = 0.0
        self._deadline: float | None = None
        self._cancelling = 0
        self._expired = False
        self.last_start = 0.0

    def arm(self, delay: float) -> ReusableTimeout:
        """Arm the deadline for *delay* seconds from now and return *self*."""
        loop = self._loop
        task = asyncio.current_task(loop)
        if task is None:
            raise RuntimeError("ReusableTimeout must be used inside an asyncio Task")
        now = loop.time()
        self.last_start = now
        deadline = now + delay
        self._task = task
        self._deadline = deadline
        self._expired = False
        self._cancelling = task.cancelling()
        handle = self._handle
        if handle is None or delay <= 0 or deadline < self._handle_when:
            if handle is not None:
                handle.cancel()
            if delay <= 0:
                self._handle = loop.call_soon(self._on_timeout)
                self._handle_when = now
            else:
                self._handle = loop.call_at(deadline, self._on_timeout)
                self._handle_when = deadline
        return self

    def __enter__(self) -> ReusableTimeout:
        """Enter the armed timeout window."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        """Disarm the active await without cancelling the underlying handle."""
        task = self._task
        self._deadline = None
        self._task = None
        if self._expired:
            self._expired = False
            if (
                task is not None
                and task.uncancel() <= self._cancelling
                and exc_type is not None
                and issubclass(exc_type, asyncio.CancelledError)
            ):
                raise TimeoutError from exc_val

    def _on_timeout(self) -> None:
        self._handle = None
        deadline = self._deadline
        if deadline is None:
            return
        if deadline > self._handle_when:
            now = self._loop.time()
            if now < deadline:
                self._handle = self._loop.call_at(deadline, self._on_timeout)
                self._handle_when = deadline
                return
        self._deadline = None
        task = self._task
        if task is not None:
            self._expired = True
            task.cancel()

    def close(self) -> None:
        """Cancel any pending timer handle; safe to call multiple times."""
        self._deadline = None
        self._task = None
        handle = self._handle
        if handle is not None:
            handle.cancel()
            self._handle = None


async def pump_stream(source: AsyncIterator[Any], queue: asyncio.Queue, *, end: object) -> None:
    """Read *source* into *queue*: each chunk, an exception as an item, then *end*.

    Run as the task a streaming response reads its upstream in, so that a
    keepalive can go out while the upstream is quiet. With a bounded queue
    (:class:`StreamQueue`) the reads pause while the response takes no chunks.

    The response stops this task by cancelling it, once it is done or its
    client is gone. Nothing more is put then -- a put on a full queue nobody
    drains would never return -- and *source* is closed, which ends the
    upstream request and gives back what was held for it (its outbound slot, a
    lease) even when the task was waiting on the queue rather than in *source*.
    A cancellation *source* raises of its own accord, with nobody cancelling
    this task, ends the stream as its end does, as it always has.
    """
    lease_cm: Any = nullcontext()
    if getattr(type(source), "_has_bundle_lease", False) is True:
        lease = getattr(source, "bundle_lease", None)
        if lease is not None:
            from serving.adapters import attempt_context

            if attempt_context.get_bundle_lease() is not lease:
                lease_cm = attempt_context.push_bundle_lease(lease, bind_task=False)
    with lease_cm:
        try:
            try:
                async for item in source:
                    await queue.put(item)
            except Exception as exc:
                await queue.put(exc)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    raise
                await queue.put(end)
                raise
            await queue.put(end)
        finally:
            close = getattr(source, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    logger.warning("Closing a stream's upstream failed", exc_info=True)


def new_completion_id() -> str:
    """Return an id identifying one completion for its whole lifetime.

    OpenAI gives every chunk of a streamed completion the same ``id``, and
    clients group or trace frames by it. Minting one per chunk therefore breaks
    grouping just as surely as the millisecond timestamps this replaced broke
    it by colliding across concurrent streams: the id has to be unique between
    completions and constant within one.

    Callers own a completion's id and pass it to every builder below; the
    default exists only so a lone chunk built outside a stream is still valid.
    """
    return f"chatcmpl-{uuid.uuid4().hex[:24]}"


def stamp_completion_id(chunk_json: dict[str, Any], completion_id: str) -> dict[str, Any]:
    """Set ``completion_id`` on a chunk an adapter minted with its own id.

    Adapters build frames without knowing which completion they belong to, so
    the router relabels them on the way out. Non-chunk payloads (errors, the
    synthetic routing frame) are left alone.
    """
    if chunk_json.get("object") == "chat.completion.chunk":
        chunk_json["id"] = completion_id
    return chunk_json


def make_stream_chunk(
    *,
    model: str,
    content: str = "",
    finish_reason: str | None = None,
    role: str | None = None,
    completion_id: str | None = None,
) -> dict[str, Any]:
    """Create a structured ``chat.completion.chunk`` payload.

    Args:
        model: Model identifier to emit in the chunk.
        content: Delta content for this chunk; empty for terminal chunks.
        finish_reason: When provided, marks the final chunk finish reason.
        role: Role for the first chunk (e.g., "assistant"). OpenAI spec requires the first chunk to include role.
        completion_id: Id shared by every chunk of this completion. Defaults to
            a fresh one, which is correct only for a standalone chunk.

    Returns:
        An OpenAI-compatible ``chat.completion.chunk`` dict, serialized once at
        the HTTP wire boundary (:func:`format_sse_frame`).
    """
    delta: dict[str, Any] = {}
    if role:
        delta["role"] = role
    if content:
        delta["content"] = content

    # If delta is empty and no finish_reason, at least include empty content
    if not delta and not finish_reason:
        delta = {"content": content}

    return {
        "id": completion_id or new_completion_id(),
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }


def done_sentinel() -> str:
    """Return the SSE stream termination sentinel line."""
    return "data: [DONE]\n\n"


def make_final_usage_chunk(
    *,
    model: str,
    messages: list[dict[str, Any]],
    total_content: str,
    prompt_tokens_override: int | None = None,
    completion_tokens_override: int | None = None,
    finish_reason: str = "stop",
    provider: str | None = None,
    base_url: str | None = None,
    reasoning_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_read_reported: bool = False,
    completion_id: str | None = None,
) -> dict[str, Any]:
    """Create the final structured chunk carrying usage metrics.

    Computes prompt/completion tokens if not provided by the caller and returns
    an OpenAI-compatible ``chat.completion.chunk`` dict containing the usage
    object and a terminal choice with the finish_reason.

    Args:
        model: Model identifier to emit in the chunk.
        messages: Chat messages for token estimation.
        total_content: Generated content for token estimation.
        prompt_tokens_override: Override for prompt tokens (if available from provider).
        completion_tokens_override: Override for completion tokens (if available from provider).
        finish_reason: Finish reason for the completion.
        provider: Provider name for routing info (enables cost calculation).
        base_url: Provider base URL for routing info (enables cost calculation).
        reasoning_tokens: Reasoning tokens count (for models like GPT-5/o1/DeepSeek-R1).
        cache_read_tokens: Tokens read from cache (for cost calculation).
        cache_write_tokens: Tokens written to cache (for cost calculation).
        cache_read_reported: Whether the provider explicitly reported cache-read usage.
        completion_id: Id shared by every chunk of this completion. Defaults to
            a fresh one, which is correct only for a standalone chunk.
    """
    prompt_tokens = (
        int(prompt_tokens_override)
        if prompt_tokens_override is not None and prompt_tokens_override > 0
        else int(estimate_prompt_tokens(messages))
    )
    completion_tokens = (
        int(completion_tokens_override)
        if completion_tokens_override is not None and completion_tokens_override > 0
        else int(estimate_text_tokens(total_content))
    )

    usage: dict[str, int] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }

    # Add optional token fields if present
    if reasoning_tokens > 0:
        usage["reasoning_tokens"] = reasoning_tokens
    # Emit cache_read even at an explicitly-reported 0 so downstream can tell a
    # reported miss from "not reported" (see UsageInfo.to_dict).
    if cache_read_reported or cache_read_tokens > 0:
        usage["cache_read_tokens"] = cache_read_tokens
    if cache_write_tokens > 0:
        usage["cache_write_tokens"] = cache_write_tokens

    chunk: dict[str, Any] = {
        "id": completion_id or new_completion_id(),
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        "usage": usage,
    }

    # Include routing info for cost calculation if provider is specified
    if provider:
        chunk["_routing"] = {
            "provider": provider,
            "base_url": base_url,
        }

    return chunk


def make_role_chunk(*, model: str, completion_id: str | None = None) -> dict[str, Any]:
    """Create the initial structured chunk specifying assistant role.

    Many OpenAI-compatible clients expect the first streaming chunk to include
    a delta with "role": "assistant" to mark the beginning of the AI message.
    This helper emits that role-only chunk without content.

    ``completion_id`` is the id every later chunk of this completion repeats;
    it defaults to a fresh one only so a standalone chunk stays valid.
    """
    return {
        "id": completion_id or new_completion_id(),
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant"},
                "finish_reason": None,
            }
        ],
    }
