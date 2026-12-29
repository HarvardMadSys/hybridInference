"""Lightweight shared async HTTP client for adapters.

Provides a shared aiohttp session with convenience helpers for JSON
requests and streaming responses. Adapters can depend on this instead
of each maintaining their own sessions.
"""

from __future__ import annotations

import asyncio
import codecs
import json as jsonlib
import logging
import re
from contextlib import aclosing, asynccontextmanager, suppress
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast

import aiohttp
import msgspec

# aiohttp's marker for "use the session default timeout". An explicit
# timeout=None is NOT equivalent: aiohttp treats it as "no timeout at all".
from aiohttp.helpers import sentinel as _aiohttp_sentinel
from pydantic_core import to_json

from serving.exceptions import (
    UpstreamModelQueued,
    UpstreamRequestTimedOut,
    is_model_queued_body,
    is_upstream_timeout_body,
)
from serving.servers.middleware.request_log import loggable_url
from serving.servers.sse import MAX_FRAME_CHARS, SSEFrameTooLarge, SSEMessage, SSEParser
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.metadata_addresses import refuse_metadata_socket
from serving.utils.upstream_errors import mask_secrets

logger = get_logger(__name__)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator, Mapping

# SGLang answers a request whose image, audio or video it cannot decode with a
# 500 -- "An exception occurred while loading IMAGE data at index 0: ... cannot
# identify image file" -- although nothing about the server is wrong: the caller
# sent bytes that are not media (seen: a chat platform's JSON error body,
# base64-encoded and labelled image/jpeg). Raised as a 500 it is scored against
# the endpoint, so one client retrying one bad attachment opened the circuit for
# every user of the model; it also rotates keys on a fault no key can fix, and
# reaches a downstream gateway as a server failure. It is the caller's input, so
# it is raised as the 400 it is. Matched on the decode failure's own wording, not
# on "500 from a multimodal model", so a genuine server error still counts.
_UNDECODABLE_MEDIA_RE = re.compile(
    r"exception occurred while loading (?:IMAGE|AUDIO|VIDEO) data|cannot identify image file"
)


def tries(count: int) -> Iterator[tuple[int, list[BaseException]]]:
    """Number the tries of one request, with a list for the errors of those that failed.

    The list is emptied when the loop over the tries ends, however it ends. An error
    leads back, through its traceback or its cause's, to the frame that kept it: the
    two would hold the request there until a full garbage collection.
    """
    failed: list[BaseException] = []
    try:
        for index in range(count):
            yield index, failed
    finally:
        failed.clear()


def _dump_json(payload: Any) -> bytes:
    r"""Serialize *payload* as compact UTF-8 JSON for upstream HTTP requests.

    Keeps non-ASCII text (such as CJK prompts) as raw UTF-8 instead of
    ``\uXXXX`` escapes and drops insignificant whitespace. Pydantic's encoder
    holds the event loop for a fraction of the time ``json.dumps`` takes for
    such text. ``json.dumps`` encodes, with ASCII escapes, what it refuses: a
    lone UTF-16 surrogate, which UTF-8 cannot encode, or nesting past 254 levels.
    """
    try:
        return to_json(payload)
    except ValueError:
        return jsonlib.dumps(payload, separators=(",", ":")).encode()


#: The headers an adapter sends its provider key in.
_KEY_HEADERS = ("Authorization", "x-api-key", "x-goog-api-key", "api-key")
#: Anything shorter is a placeholder for a server that asks for no key
#: (``EMPTY``), and a word its messages may use.
_MIN_KEY_CHARS = 8


def _sent_keys(headers: Mapping[str, str] | None) -> list[str]:
    """Return the provider keys that *headers*, a request's, carry."""
    keys = [str((headers or {}).get(name, "")).rpartition(" ")[2] for name in _KEY_HEADERS]
    return [key for key in keys if len(key) >= _MIN_KEY_CHARS]


def mask_sent_keys(text: str, headers: Mapping[str, str] | None) -> str:
    """*text*, an upstream's error, without the key that its request's *headers* carried.

    The key reads ``***``, whatever its form: a provider may repeat it, and what
    it says of a request reaches the caller and the logs.
    """
    return mask_secrets(text, _sent_keys(headers))


class SentKeyMask:
    """:func:`mask_sent_keys` for bytes that go on to the caller as they arrive.

    A read may end in the middle of the key. So the end of what was read waits
    here for the next read while it could be the start of the key.
    """

    def __init__(self, headers: Mapping[str, str] | None) -> None:
        self._keys = sorted((key.encode() for key in _sent_keys(headers)), key=len, reverse=True)
        self._held = b""

    def feed(self, read: bytes) -> bytes:
        """Return what can go on now, without the key."""
        read = self.flush() + read
        for key in self._keys:
            read = read.replace(key, b"***")
        starts = (key[:size] for key in self._keys for size in range(len(key) - 1, 0, -1))
        self._held = max((start for start in starts if read.endswith(start)), key=len, default=b"")
        return read.removesuffix(self._held)

    def flush(self) -> bytes:
        """Return the bytes that waited for a next read."""
        held, self._held = self._held, b""
        return held


def upstream_status_error(resp: Any, error_body: str) -> aiohttp.ClientResponseError:
    """Build the ``ClientResponseError`` raised for an upstream error response.

    The upstream body rides along as ``error_body`` so the provider's own message
    survives for logging and user-facing display. One construction for both the
    JSON and the streaming path, so the status they raise cannot drift apart.

    The key the request carried reads ``***`` in the body and the reason
    (:func:`mask_sent_keys`).
    """
    headers = getattr(resp.request_info, "headers", None)
    error_body = mask_sent_keys(error_body, headers)
    status = resp.status
    message = mask_sent_keys(resp.reason or "Unknown error", headers)
    if status == 500 and error_body and _UNDECODABLE_MEDIA_RE.search(error_body):
        status = 400
        message = "Bad Request (upstream answered 500: the request's media could not be decoded)"
        logger.info(
            "upstream_media_rejection",
            extra={"event": "upstream_media_rejection", "upstream_status": resp.status},
        )
    queued = status == 503 and is_model_queued_body(error_body)
    error_type: type[aiohttp.ClientResponseError] = aiohttp.ClientResponseError
    if queued:
        error_type = UpstreamModelQueued
    elif status == 504 and is_upstream_timeout_body(error_body):
        error_type = UpstreamRequestTimedOut
    error = error_type(
        request_info=resp.request_info,
        history=resp.history,
        status=status,
        message=message,
        headers=resp.headers,
    )
    if queued:
        error.retry_after = _retry_after_seconds(resp.headers)  # type: ignore[attr-defined]
    if error_body:
        error.error_body = error_body  # type: ignore[attr-defined]
    return error


def _retry_after_seconds(headers: Any) -> float | None:
    """Return a ``Retry-After`` header given in seconds, ``None`` otherwise."""
    value = headers.get("Retry-After") if headers is not None else None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


# -- What an upstream response may make the gateway hold ----------------------

#: Error responses are read for the provider's message only. This much holds
#: any provider's; the rest of the body is not read.
MAX_ERROR_BODY_BYTES = 64 * 1024

#: The largest non-streaming response body read. Generous on purpose: the
#: biggest legitimate answers -- an embeddings batch of large vectors encoded as
#: JSON floats, a long completion with ``top_logprobs`` -- reach about a hundred
#: MiB. What it bounds is an upstream that never stops sending, which the total
#: timeout alone lets fill memory at line rate for as long as it runs.
MAX_RESPONSE_BODY_BYTES = 256 * 1024 * 1024

#: An NDJSON line may be as long as an SSE frame, for the same reasons.
MAX_LINE_CHARS = MAX_FRAME_CHARS

_READ_CHUNK_BYTES = 64 * 1024

#: A JSON response this long or longer is decoded a part at a time, the event
#: loop running between the parts (:func:`loads_yielding`). Shorter ones decode
#: in about 10 ms, and in one piece.
YIELDING_DECODE_MIN_CHARS = 1024 * 1024

#: About how much of a large JSON response is decoded between two turns of the
#: event loop: some 5 ms of the C decoder.
_YIELDING_DECODE_SLICE_CHARS = 256 * 1024

#: Connection bounds for a request with no total timeout -- a stream, which then
#: runs for as long as generation does. ``connect`` covers the whole acquisition
#: of a connection (a wait for the pool, DNS, the handshakes), ``sock_connect``
#: the TCP and TLS handshake with one address. Without them a stream to an
#: unreachable host waited as long as the kernel kept retrying, and one waiting
#: for a pooled connection waited forever, holding its user's and its
#: provider's slots the whole time.
STREAM_CONNECT_TIMEOUT_S = 30.0
STREAM_SOCK_CONNECT_TIMEOUT_S = 10.0

#: The most connections the shared upstream pool keeps open at once. A safety
#: net, far above what the gateway's own limits let through (64 per provider
#: key): at the per-process open-file limit, a connection's ``EMFILE`` failed
#: every request in the process, client sockets and database connections
#: included, not only the upstream one. Capped at half that limit, since each
#: relayed request also holds its client's socket (see
#: :func:`upstream_connection_limit`).
MAX_UPSTREAM_CONNECTIONS = 4096
_MIN_UPSTREAM_CONNECTIONS = 256


def upstream_connection_limit() -> int:
    """Return how many connections the shared upstream pool may open at once.

    Half the process's soft open-file limit, between 256 and
    :data:`MAX_UPSTREAM_CONNECTIONS`. A request past it waits for a pooled
    connection, within its connect timeout, instead of failing on a file
    descriptor it cannot get.
    """
    try:
        import resource

        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (ImportError, OSError, ValueError):
        return MAX_UPSTREAM_CONNECTIONS
    if soft == resource.RLIM_INFINITY or soft <= 0:
        return MAX_UPSTREAM_CONNECTIONS
    return max(_MIN_UPSTREAM_CONNECTIONS, min(MAX_UPSTREAM_CONNECTIONS, soft // 2))


class UpstreamPayloadTooLarge(aiohttp.ClientPayloadError):
    """An upstream response body, or one frame of a stream, passed the size read.

    A ``ClientPayloadError``, the type a truncated body raises, so every caller
    already fails the attempt for it as for any other broken upstream payload:
    the router records it against the endpoint and falls back, and a stream ends
    with the usual upstream error.
    """


def stream_timeout(timeout: aiohttp.ClientTimeout | None = None) -> aiohttp.ClientTimeout:
    """Return the timeout for opening a stream: ``timeout`` with connection bounds.

    A missing ``timeout`` means no total, as a generation runs as long as it
    runs. Whatever the caller set (``total``, ``sock_read``) is kept; only an
    unset ``connect`` / ``sock_connect`` is filled in. Running out of either
    raises ``aiohttp.ConnectionTimeoutError``, a ``ClientError`` and a
    ``TimeoutError``, which callers already treat as a failed attempt that has
    sent nothing: the router falls back from it like any unreachable upstream.
    """
    if timeout is None:
        timeout = aiohttp.ClientTimeout(total=None)
    return connect_bounded(timeout)


_BOUNDED_TIMEOUT_CACHE: tuple[aiohttp.ClientTimeout, aiohttp.ClientTimeout] | None = None


def connect_bounded(timeout: aiohttp.ClientTimeout) -> aiohttp.ClientTimeout:
    """Return *timeout* with a bounded ``connect`` / ``sock_connect`` where it has none.

    Non-streaming requests need the bounds as much as streams do: their total
    timeout (600 s for a completion) was all that bounded opening the
    connection, so a black-holed host held a request for as long as the kernel
    retried its SYN, about 127 s per key, before it could fail over.
    """
    global _BOUNDED_TIMEOUT_CACHE
    if timeout.connect is not None and timeout.sock_connect is not None:
        return timeout
    cached = _BOUNDED_TIMEOUT_CACHE
    if cached is not None and cached[0] is timeout:
        return cached[1]
    bounded = aiohttp.ClientTimeout(
        total=timeout.total,
        connect=STREAM_CONNECT_TIMEOUT_S if timeout.connect is None else timeout.connect,
        sock_read=timeout.sock_read,
        sock_connect=(
            STREAM_SOCK_CONNECT_TIMEOUT_S if timeout.sock_connect is None else timeout.sock_connect
        ),
        ceil_threshold=timeout.ceil_threshold,
    )
    _BOUNDED_TIMEOUT_CACHE = (timeout, bounded)
    return bounded


async def read_body(resp: Any, limit: int | None = None) -> bytes:
    """Read a response body, refusing one longer than ``limit`` bytes.

    ``limit`` defaults to :data:`MAX_RESPONSE_BODY_BYTES`. A ``Content-Length``
    over it is refused before anything is read; otherwise the body is counted as
    it arrives and refused the moment it passes the limit, so no more than
    ``limit`` bytes are ever held.

    Raises:
        UpstreamPayloadTooLarge: The body is longer than ``limit``.
    """
    if limit is None:
        limit = MAX_RESPONSE_BODY_BYTES
    declared = resp.content_length
    if declared is not None and declared > limit:
        raise UpstreamPayloadTooLarge(
            f"upstream response body of {declared} bytes exceeds the {limit}-byte limit"
        )
    content = resp.content
    read_fn = getattr(content, "read", None)
    at_eof_fn = getattr(content, "at_eof", None)
    if read_fn is not None and at_eof_fn is not None:
        first = await read_fn(_READ_CHUNK_BYTES)
        size = len(first)
        if size > limit:
            raise UpstreamPayloadTooLarge(f"upstream response body exceeds the {limit}-byte limit")
        if not first or at_eof_fn():
            return first
        chunks: list[bytes] = [first]
        while True:
            chunk = await read_fn(_READ_CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise UpstreamPayloadTooLarge(
                    f"upstream response body exceeds the {limit}-byte limit"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    chunks = []
    size = 0
    async for chunk in content.iter_chunked(_READ_CHUNK_BYTES):
        size += len(chunk)
        if size > limit:
            raise UpstreamPayloadTooLarge(f"upstream response body exceeds the {limit}-byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


async def read_at_most(resp: Any, limit: int) -> bytes:
    """Read a response body to its end, but no more than ``limit + 1`` bytes.

    For a caller that refuses a body longer than ``limit`` itself, after it has
    looked at the status: a result longer than ``limit`` says the body was.
    ``StreamReader.read(n)`` alone is not enough, because it returns what has
    arrived so far, which is only the start of a body that arrives in several
    reads.
    """
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.content.iter_chunked(_READ_CHUNK_BYTES):
        piece = chunk[: limit + 1 - size]
        chunks.append(piece)
        size += len(piece)
        if size > limit:
            break
    return b"".join(chunks)


async def read_error_text(resp: Any, limit: int | None = None) -> str:
    """Return the start of an error response's body as text: at most ``limit`` bytes.

    ``limit`` defaults to :data:`MAX_ERROR_BODY_BYTES`. Only the provider's
    message is wanted from the body, so the rest is left unread (the connection
    is then closed rather than reused). Decoded with the response's charset,
    UTF-8 by default; a malformed byte costs a replacement character, not the
    message.
    """
    if limit is None:
        limit = MAX_ERROR_BODY_BYTES
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.content.iter_chunked(_READ_CHUNK_BYTES):
        piece = chunk[: limit - size]
        chunks.append(piece)
        size += len(piece)
        if size >= limit:
            break
    return b"".join(chunks).decode(_response_charset(resp), errors="replace")


def _response_charset(resp: Any) -> str:
    """The charset ``resp`` declares, when Python knows it; UTF-8 otherwise."""
    charset = getattr(resp, "charset", None)
    if charset:
        try:
            return codecs.lookup(charset).name
        except LookupError:
            pass
    return "utf-8"


# What ``ClientResponse.json`` accepts by default: application/json and any
# ``+json`` type.
_JSON_CONTENT_TYPE_RE = re.compile(r"^application/(?:[\w.+-]+?\+)?json")


#: Where an answer holds its result: completions, embeddings, Gemini and Messages.
_RESULT_FIELDS = ("choices", "data", "candidates", "content")


def _may_be_an_error(answer: Any) -> bool:
    """Return whether the JSON *answer* of a 200 has no result, or an error beside it."""
    if not isinstance(answer, dict) or answer.get("error"):
        return True
    choices = answer.get("choices")
    if isinstance(choices, list) and any(isinstance(c, dict) and c.get("error") for c in choices):
        return True
    return not any(answer.get(field) for field in _RESULT_FIELDS)


async def _json_from_body(resp: Any, body: bytes, headers: dict[str, str] | None) -> Any:
    """Decode a body read with :func:`read_body` as ``resp.json()`` would have.

    The same content-type check (an ``aiohttp.ContentTypeError`` for anything
    but JSON), ``None`` for an empty body, and the declared charset. A large
    body is decoded with :func:`loads_yielding`, so the event loop keeps
    running while it is.

    An error the upstream reports in a 200 is decoded without the key that
    *headers*, the request's, carried (:func:`mask_sent_keys`). A result is
    never searched for it.
    """
    content_type = str(resp.headers.get("Content-Type", "")).lower()
    if not _JSON_CONTENT_TYPE_RE.match(content_type):
        raise aiohttp.ContentTypeError(
            resp.request_info,
            resp.history,
            status=resp.status,
            message=f"Attempt to decode JSON with unexpected mimetype: {content_type}",
            headers=resp.headers,
        )
    stripped = body.strip()
    if not stripped:
        return None
    charset = _response_charset(resp)
    if len(stripped) < YIELDING_DECODE_MIN_CHARS and charset.lower().replace("_", "-") in (
        "utf-8",
        "utf8",
        "ascii",
    ):
        try:
            answer = msgspec.json.decode(stripped)
        except msgspec.DecodeError:
            text = stripped.decode(charset)
            answer = await _loads(text)
        else:
            if _may_be_an_error(answer):
                text = stripped.decode(charset)
                masked = mask_sent_keys(text, headers)
                if masked != text:
                    answer = await _loads(masked)
            return answer
    else:
        text = stripped.decode(charset)
        answer = await _loads(text)
    if _may_be_an_error(answer):
        masked = mask_sent_keys(text, headers)
        if masked != text:
            answer = await _loads(masked)
    return answer


async def _loads(text: str) -> Any:
    """Decode *text* in one piece when that is quick, else with :func:`loads_yielding`."""
    if len(text) < YIELDING_DECODE_MIN_CHARS:
        return jsonlib.loads(text)
    return await loads_yielding(text)


_JSON_DECODER = jsonlib.JSONDecoder()
# JSON's own whitespace: what ``json.decoder`` skips between tokens.
_JSON_WHITESPACE = re.compile(r"[ \t\n\r]*")


def _skip_whitespace(text: str, pos: int) -> int:
    """Return the position of the first non-whitespace character at or after *pos*."""
    match = _JSON_WHITESPACE.match(text, pos)
    return match.end() if match else pos


async def loads_yielding(text: str) -> Any:
    """Return ``json.loads(text)``, letting the event loop run while it decodes.

    ``json.loads`` holds the GIL from the first character to the last, so
    running it in a thread does not free the loop either: a 40 MiB embeddings
    response took 0.6 s, all of it a stall for every other request. Here the
    top-level object's members, and each element of an array of objects or
    arrays it holds, are decoded one at a time by the same decoder, yielding to
    the loop every :data:`_YIELDING_DECODE_SLICE_CHARS` or so. An embeddings
    response is one such array, with one vector per element.

    The result is what ``json.loads`` returns; malformed text raises
    ``json.JSONDecodeError`` as it does, though the message may differ.
    """
    decoder = _YieldingDecoder(text)
    value, pos = await decoder.value(_skip_whitespace(text, 0), depth=0)
    pos = _skip_whitespace(text, pos)
    if pos != len(text):
        raise jsonlib.JSONDecodeError("Extra data", text, pos)
    return value


class _YieldingDecoder:
    """The container walk behind :func:`loads_yielding`."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._yielded_at = 0

    async def value(self, pos: int, *, depth: int) -> tuple[Any, int]:
        """Decode the value at *pos* and return it with the position after it.

        The top level and, one level down, an array whose first element is an
        object or an array are walked; any other value is decoded in one piece.
        """
        text = self._text
        opener = text[pos] if pos < len(text) else ""
        if depth == 0 and opener == "{":
            return await self._object(pos + 1, depth)
        if opener == "[" and (depth == 0 or (depth == 1 and self._holds_containers(pos))):
            return await self._array(pos + 1, depth)
        value, end = _JSON_DECODER.raw_decode(text, pos)
        if end - self._yielded_at >= _YIELDING_DECODE_SLICE_CHARS:
            self._yielded_at = end
            await asyncio.sleep(0)
        return value, end

    def _holds_containers(self, pos: int) -> bool:
        first = _skip_whitespace(self._text, pos + 1)
        return first < len(self._text) and self._text[first] in "{["

    def _skip(self, pos: int) -> int:
        return _skip_whitespace(self._text, pos)

    def _expect(self, pos: int, char: str, message: str) -> int:
        if pos >= len(self._text) or self._text[pos] != char:
            raise jsonlib.JSONDecodeError(message, self._text, pos)
        return pos + 1

    async def _object(self, pos: int, depth: int) -> tuple[dict[str, Any], int]:
        text = self._text
        members: dict[str, Any] = {}
        pos = self._skip(pos)
        if pos < len(text) and text[pos] == "}":
            return members, pos + 1
        while True:
            if pos >= len(text) or text[pos] != '"':
                raise jsonlib.JSONDecodeError(
                    "Expecting property name enclosed in double quotes", text, pos
                )
            key, pos = _JSON_DECODER.raw_decode(text, pos)
            pos = self._skip(self._expect(self._skip(pos), ":", "Expecting ':' delimiter"))
            members[key], pos = await self.value(pos, depth=depth + 1)
            pos = self._skip(pos)
            if pos < len(text) and text[pos] == "}":
                return members, pos + 1
            pos = self._skip(self._expect(pos, ",", "Expecting ',' delimiter"))

    async def _array(self, pos: int, depth: int) -> tuple[list[Any], int]:
        text = self._text
        elements: list[Any] = []
        pos = self._skip(pos)
        if pos < len(text) and text[pos] == "]":
            return elements, pos + 1
        while True:
            element, pos = await self.value(pos, depth=depth + 1)
            elements.append(element)
            pos = self._skip(pos)
            if pos < len(text) and text[pos] == "]":
                return elements, pos + 1
            pos = self._skip(self._expect(pos, ",", "Expecting ',' delimiter"))


class _LineSplitter:
    """Split decoded text into lines without copying or rescanning what it holds.

    The line still waiting for its newline is kept as the pieces it arrived in,
    and only new text is searched: appending each read to one string and
    searching all of it instead was quadratic in the length of a line.

    Raises ``UpstreamPayloadTooLarge`` once a line passes ``max_chars``.
    """

    def __init__(self, max_chars: int | None = None) -> None:
        self._pending: list[str] = []
        self._pending_chars = 0
        self._max_chars = MAX_LINE_CHARS if max_chars is None else max_chars

    def feed(self, text: str) -> list[str]:
        lines: list[str] = []
        pos = 0
        while (end := text.find("\n", pos)) >= 0:
            lines.append(self.flush() + text[pos:end])
            pos = end + 1
        if pos < len(text):
            rest = text[pos:]
            self._pending.append(rest)
            self._pending_chars += len(rest)
            if self._pending_chars > self._max_chars:
                raise UpstreamPayloadTooLarge(
                    f"upstream NDJSON line exceeded {self._max_chars} characters without ending"
                )
        return lines

    def flush(self) -> str:
        """Return the unfinished line, and start a new one."""
        text = "".join(self._pending)
        self._pending = []
        self._pending_chars = 0
        return text


class UpstreamRedirectRefused(aiohttp.ClientResponseError):
    """An upstream answered with a redirect, which the gateway never follows.

    Following one would send the request -- its body, and the provider key in
    whichever header the provider reads it from (aiohttp drops only
    ``Authorization`` on a redirect to another origin) -- wherever the upstream
    pointed, an address on the gateway's own network included, which nothing
    validated. So no session an adapter reaches the network through follows
    one (:func:`_refusing_redirects`): the shared session and an admin's probe
    (:func:`probe_session`) raise this instead.

    A ``ClientResponseError`` with status 502: a redirect is no answer the
    gateway can pass on, so the caller is answered as for any other upstream
    fault, and routing treats it as one. ``redirect_status`` is the redirect's
    own status; where it pointed is not kept.
    """

    def __init__(self, *, request_info: aiohttp.RequestInfo, redirect_status: int) -> None:
        super().__init__(
            request_info=request_info,
            history=(),
            status=502,
            message=(
                f"upstream answered with a redirect (HTTP {redirect_status}), which is not followed"
            ),
        )
        self.redirect_status = redirect_status


async def _refuse_redirect(
    _session: aiohttp.ClientSession, _ctx: Any, params: aiohttp.TraceRequestRedirectParams
) -> None:
    # Raised before the redirect is followed; aiohttp closes the response, so
    # its connection is not returned to the pool half read.
    raise UpstreamRedirectRefused(
        request_info=params.response.request_info,
        redirect_status=params.response.status,
    )


_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _refusing_redirects() -> aiohttp.TraceConfig:
    """Return a trace that raises :class:`UpstreamRedirectRefused` instead of following a redirect.

    A session-wide refusal, so it holds for every request made through the
    session, including those an adapter sends through the session itself
    rather than through :class:`AsyncHTTPClient`.
    """
    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(_refuse_redirect)
    return trace


def _wrap_no_redirect_session(session: aiohttp.ClientSession) -> aiohttp.ClientSession:
    """Refuse upstream redirects on *session* without per-request ``TraceConfig`` overhead.

    Enforces the exact redirect refusal contract of :func:`_refusing_redirects`
    across every request sent through *session* (including adapters calling
    ``session.post`` directly), while keeping a plain ``ClientSession`` instance
    and avoiding per-request ``Trace`` / ``aiosignal`` dispatch across all 8
    aiohttp lifecycle signals.
    """
    orig_request = session._request

    async def _request_no_redirects(
        method: str, str_or_url: Any, **kwargs: Any
    ) -> aiohttp.ClientResponse:
        allow_redirects = kwargs.get("allow_redirects", True)
        kwargs["allow_redirects"] = False
        resp = await orig_request(method, str_or_url, **kwargs)
        if allow_redirects and resp.status in _REDIRECT_STATUSES:
            req_info = resp.request_info
            status = resp.status
            resp.close()
            raise UpstreamRedirectRefused(
                request_info=req_info,
                redirect_status=status,
            )
        return resp

    session._request = _request_no_redirects  # type: ignore[method-assign]
    return session


#: The session of the upstream probe the current task is running, if any.
_PROBE_SESSION: ContextVar[aiohttp.ClientSession | None] = ContextVar(
    "upstream_probe_session", default=None
)


@asynccontextmanager
async def probe_session(socket_factory: Any) -> AsyncIterator[None]:
    """Send this task's upstream requests through a short-lived probe session.

    For an admin checking an upstream before it is saved: every request any
    adapter makes in the block (they all reach the network through
    :meth:`AsyncHTTPClient._ensure_session`) uses a session of its own, whose
    connector opens each socket through *socket_factory* and never reuses one
    (``force_close``), and which follows no redirect
    (:class:`UpstreamRedirectRefused`). The shared session and its pool, which
    serve inference, are untouched. Each request to the Usage Insights agent
    bridge runs in one as well (:mod:`serving.admin.usage_insights_engine`), so
    that none rides a pooled connection.
    """
    session = _wrap_no_redirect_session(
        aiohttp.ClientSession(
            timeout=connect_bounded(aiohttp.ClientTimeout(total=60)),
            connector=aiohttp.TCPConnector(socket_factory=socket_factory, force_close=True),
            json_serialize_bytes=_dump_json,
        )
    )
    token = _PROBE_SESSION.set(session)
    try:
        yield
    finally:
        _PROBE_SESSION.reset(token)
        await session.close()


class AsyncHTTPClient:
    """Shared async HTTP client with a single underlying session."""

    _shared: AsyncHTTPClient | None = None

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    @classmethod
    def shared(cls) -> AsyncHTTPClient:
        """Get or create a shared AsyncHTTPClient instance."""
        if cls._shared is None:
            cls._shared = AsyncHTTPClient()
        return cls._shared

    async def _ensure_session(self) -> aiohttp.ClientSession:
        probe = _PROBE_SESSION.get()
        if probe is not None:
            # An admin's probe of an upstream not yet saved (see probe_session).
            return probe
        if self._session is None or self._session.closed:
            # Set a conservative default timeout; callers can override per request.
            timeout = connect_bounded(aiohttp.ClientTimeout(total=60))
            # Every adapter's upstream request goes through this connector, so
            # it is where a Base URL whose name now resolves to a cloud metadata
            # endpoint is refused -- whatever it resolved to when it was saved.
            #
            # No connection limit per host, and only a safety net in total.
            # What bounds the gateway's upstream concurrency is its own
            # admission -- each user's concurrency limit, the per-account
            # outbound limiter (``upstream_limiter``), engine holds for local
            # servers -- and a request holds its slots there while it waits
            # here. A pool limit under those ceilings only made the next
            # request queue behind the pool instead: the 51st concurrent stream
            # to one provider host waited, with no timeout at all, for one of
            # fifty streams that each run for minutes. The total limit sits far
            # above them, and below the open-file limit, where a connection
            # failing with EMFILE took the rest of the process down with it; a
            # request past it waits within its connect timeout.
            connector = aiohttp.TCPConnector(
                limit=upstream_connection_limit(),
                limit_per_host=0,
                socket_factory=refuse_metadata_socket,
            )
            self._session = _wrap_no_redirect_session(
                aiohttp.ClientSession(
                    timeout=timeout,
                    connector=connector,
                    json_serialize_bytes=_dump_json,
                )
            )
        return self._session

    async def json_post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
        max_body_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Send a POST request with JSON payload, exactly once.

        Never retried: a completion POST is not idempotent, so sending it again
        after a timeout can bill the generation twice, and after a 429 it only
        hammers the provider. Resilience comes from the router's fallback chain.

        On a non-2xx response, the upstream body is read and attached to the
        raised ``ClientResponseError`` as ``error_body`` so the actual provider
        error message survives for logging and user-facing display (the URL is
        scrubbed downstream before any user sees it).

        ``timeout=None`` means "use the session default" (60s). It must NOT be
        forwarded verbatim: aiohttp treats an explicit ``None`` as *no timeout
        at all*, which would let a black-holed upstream hold the request (and
        its connection-pool slot) forever. Opening the connection is bounded
        either way (:func:`connect_bounded`).

        The body is read up to ``max_body_bytes``, by default
        :data:`MAX_RESPONSE_BODY_BYTES` (a longer one raises
        ``UpstreamPayloadTooLarge``), an error body up to
        :data:`MAX_ERROR_BODY_BYTES`.
        """
        session = await self._ensure_session()
        async with session.post(
            url,
            json=json,
            headers=headers,
            timeout=connect_bounded(timeout) if timeout is not None else _aiohttp_sentinel,
        ) as resp:
            if resp.status >= 400:
                error_body = ""
                with suppress(Exception):
                    error_body = await read_error_text(resp)
                raise upstream_status_error(resp, error_body)
            body = await read_body(resp, max_body_bytes)
            return cast("dict[str, Any]", await _json_from_body(resp, body, headers))

    async def json_get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
        max_body_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Send a GET request and return its JSON body; errors as in :meth:`json_post`."""
        session = await self._ensure_session()
        async with session.get(
            url,
            headers=headers,
            timeout=connect_bounded(timeout) if timeout is not None else _aiohttp_sentinel,
        ) as resp:
            if resp.status >= 400:
                error_body = ""
                with suppress(Exception):
                    error_body = await read_error_text(resp)
                raise upstream_status_error(resp, error_body)
            body = await read_body(resp, max_body_bytes)
            return cast("dict[str, Any]", await _json_from_body(resp, body, headers))

    async def stream_post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
        mode: str = "sse",
        single_attempt: bool = False,
        before_attempt: Callable[[], None] | None = None,
    ) -> AsyncIterator[str]:
        """Stream a POST request line-by-line.

        Performs at most one transparent retry when the underlying TCP socket
        was a stale pooled keep-alive connection that the upstream had already
        dropped. A clean half-close surfaces as ``ServerDisconnectedError``,
        but a socket the upstream reset with a TCP RST (or a half-open one we
        write into) instead surfaces as ``ClientOSError`` / ``ConnectionResetError``
        (ECONNRESET) or ``BrokenPipeError`` (EPIPE). All are raised from
        ``session.post(...).__aenter__()`` — i.e. while sending the request and
        reading status/headers, before any response body byte has been read —
        so retrying once on a fresh connection is safe: the upstream has not
        begun responding, so it never sees a duplicate after it started work.
        The retry is scoped to that connect phase only; once ``__aenter__``
        returns, body iteration runs once with no retry.

        A ``ClientConnectorError`` (DNS failure, connection refused, TLS error
        on a *fresh* connection) is a genuine connectivity failure rather than
        a stale pooled socket, so it propagates without a retry.

        Args:
            url: Target URL.
            json: JSON payload.
            headers: Optional headers.
            timeout: Optional timeout override.
            single_attempt: Disable connection retries for a single-use engine grant.
            mode: Streaming mode - "sse" for Server-Sent Events, "ndjson" for
                  newline-delimited JSON, or "auto" to detect from Content-Type.

        Yields:
            Lines from the response (SSE format or raw lines).

        Raises:
            aiohttp.ClientResponseError: If the response status is not 2xx.
        """
        session = await self._ensure_session()
        # Streaming responses can run for minutes (LLM generation + queue time).
        # Let the upstream manage its own lifecycle via [DONE] sentinel -- but
        # not the connection: opening one is bounded (see ``stream_timeout``).
        timeout = stream_timeout(timeout)

        # Phase 1: open connection. Retry once on a stale pooled keep-alive
        # socket, whether it surfaces as a clean disconnect or a reset/broken
        # pipe. A fresh-connection failure (ClientConnectorError: DNS, refused,
        # TLS) and anything else (mid-stream payload error) propagates so the
        # router can decide what to do.
        max_attempts = 1 if single_attempt else 2
        cm: Any = None
        resp: Any = None
        for attempt, stale in tries(max_attempts):
            if before_attempt is not None:
                try:
                    before_attempt()
                except BaseException as policy_exc:
                    if stale:
                        policy_exc.uncharged_policy_refusal = False  # type: ignore[attr-defined]
                        from routing.routers import AllCircuitsOpenError, TargetUnavailableError

                        if isinstance(policy_exc, TargetUnavailableError) and not isinstance(
                            policy_exc, AllCircuitsOpenError
                        ):
                            raise stale[-1] from policy_exc
                        policy_exc.prior_upstream_error = stale[-1]  # type: ignore[attr-defined]
                    raise
            cm = session.post(url, json=json, headers=headers, timeout=timeout)
            try:
                resp = await cm.__aenter__()
                break
            except (
                aiohttp.ServerDisconnectedError,
                aiohttp.ClientOSError,
                ConnectionResetError,
            ) as err:
                # ClientConnectorError (subclass of ClientOSError) means we
                # never had a connection to go stale — a real connectivity
                # failure. Don't retry it, and give up after the last attempt.
                if isinstance(err, aiohttp.ClientConnectorError) or attempt == max_attempts - 1:
                    raise
                stale.append(err)
                from serving.adapters import attempt_context

                ctx = req_ctx.get()
                provider = attempt_context.get_attempt_state().provider or str(
                    ctx.get("provider", "unknown")
                )
                logger.info(
                    "http_retry",
                    extra={
                        "event": "http_retry",
                        "provider": provider,
                        "reason": type(err).__name__,
                        "attempt": attempt + 1,
                    },
                )
                logger.warning(
                    "Stale keep-alive socket on stream_post %s; retrying once", loggable_url(url)
                )

        assert resp is not None and cm is not None

        # Phase 2: stream body. Manual __aexit__ because __aenter__ ran inside
        # the retry loop above. Surface any in-flight exception to __aexit__
        # so aiohttp can abort the connection rather than release it back to
        # the pool. No local may keep that exception: its traceback holds this
        # frame, and the two would keep the request body until a full garbage
        # collection, for as long as a router still held the error of a refused
        # attempt while another one streamed.
        try:
            async for chunk in self._iterate_response_body(resp, mode, url, headers):
                yield chunk
        except BaseException as exc:
            await cm.__aexit__(type(exc), exc, exc.__traceback__)
            raise
        else:
            await cm.__aexit__(None, None, None)

    async def _iterate_response_body(
        self, resp: Any, mode: str, url: str, headers: dict[str, str] | None
    ) -> AsyncIterator[str]:
        """Yield SSE / NDJSON lines from an already-connected response.

        No retry: any failure here means the upstream has begun responding,
        so resending the request would risk duplicate generation side effects
        and double billing.
        """
        # Check status and read error body if present before raising
        if resp.status >= 400:
            error_body = ""
            with suppress(Exception):
                error_body = await read_error_text(resp)

            raise upstream_status_error(resp, error_body)

        # Detect content type for streaming mode if requested
        content_type = str(resp.headers.get("Content-Type", "")).lower()
        detected_mode = mode
        if mode == "auto":
            if "text/event-stream" in content_type:
                detected_mode = "sse"
            elif (
                "application/x-ndjson" in content_type
                or "ndjson" in content_type
                or "application/json" in content_type
            ):
                # Many upstreams return a single JSON object for stream endpoints.
                # Treat it as NDJSON and flush the tail at end.
                detected_mode = "ndjson"
            else:
                # Default to SSE when unsure
                detected_mode = "sse"

        if detected_mode == "sse":
            logger.debug(
                f"Connected to {loggable_url(url)}, status={resp.status}, "
                f"type={content_type or 'unknown'}"
            )
            logger.debug(f"Response headers: {dict(resp.headers)}")

            # The debug lines show how the stream begins, without the key of the
            # request (*headers*), which an error in it may repeat.
            debugging = logger.isEnabledFor(logging.DEBUG)
            key_mask = SentKeyMask(headers)

            parser = SSEParser(max_frame_chars=MAX_FRAME_CHARS)
            chunk_count = 0
            message_count = 0

            async def _frames() -> AsyncIterator[SSEMessage]:
                """Yield parsed frames, including the one the body end held back.

                The flush sits *after* the read loop, so it runs only on a clean
                end of body: an aborted read (ClientPayloadError, a reset) raises
                out of ``iter_chunked`` and never reaches it, which keeps a real
                truncation a truncation rather than capping it with a frame that
                was never fully received.
                """
                nonlocal chunk_count
                async for raw in resp.content.iter_chunked(4096):
                    chunk_count += 1
                    shown = key_mask.feed(raw) if debugging else b""
                    if chunk_count <= 5 or chunk_count % 10 == 0:
                        logger.debug(f"Chunk {chunk_count}: received {len(raw)} bytes")
                        # Show first few bytes to debug encoding issues
                        preview = shown[:200].decode("utf-8", errors="replace")
                        logger.debug(f"Chunk {chunk_count} preview: {preview}")

                    try:
                        messages = parser.feed(raw)
                    except SSEFrameTooLarge as exc:
                        raise UpstreamPayloadTooLarge(str(exc)) from exc
                    if messages and chunk_count <= 5:
                        logger.debug(
                            f"Chunk {chunk_count} parser produced {len(messages)} messages"
                        )

                    for msg in messages:
                        yield msg

                # Not every upstream terminates its last frame with the blank
                # line SSE asks for -- some close the body right after
                # ``data: [DONE]`` or the final ``finish_reason`` chunk. Emitting
                # it here is what keeps that terminal signal: without the flush
                # the frame dies in the parser's buffer, and the adapter reports
                # a complete generation as an incomplete stream (which then
                # counts against the endpoint's availability). The NDJSON branch
                # below has always flushed its tail for the same reason.
                for msg in parser.flush():
                    logger.debug("Emitting SSE frame held back at end of body")
                    yield msg

            # ``aclosing`` so the inner generator is finalized the moment this
            # one is -- on the [DONE] return, and on the client disconnect that
            # closes this generator mid-stream. Without it the read loop would
            # sit unfinalized until the event loop's async-generator hooks got
            # to it, holding the response body open past the point the caller
            # gave up on it.
            async with aclosing(_frames()) as frames:
                async for msg in frames:
                    if not msg.data:
                        logger.debug("Empty message data, skipping")
                        continue

                    message_count += 1
                    shown = mask_sent_keys(msg.data, headers) if debugging else ""
                    if message_count <= 10 or message_count % 10 == 0:
                        logger.debug(f"Message {message_count} SSE data: {shown[:200]}")

                    # Preserve legacy adapter expectations (no trailing newlines)
                    if msg.data.strip() == "[DONE]":
                        logger.debug(
                            f"Received [DONE], total chunks: {chunk_count}, total messages: {message_count}"
                        )
                        yield "data: [DONE]"
                        return

                    if message_count <= 5:
                        logger.debug(f"Yielding message {message_count}: data: {shown[:200]}")
                    yield f"data: {msg.data}"

            logger.info(f"Stream complete: chunks={chunk_count}, messages={message_count}")
        else:
            # Incremental UTF-8 decode + line buffering
            # ``errors="replace"`` for the same reason as the SSE parser: the
            # strict decoder raises for a whole 4 KiB read, and the handler that
            # caught it dropped every line in that read. The comment it carried
            # ("wait for next chunk to complete sequence") described something
            # the incremental decoder already does on its own -- ``final=False``
            # buffers a multibyte sequence split across chunks rather than
            # raising -- so the except branch only ever fired on genuinely
            # invalid bytes, and paid for one bad byte with the whole read.
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            lines = _LineSplitter()
            async for raw in resp.content.iter_chunked(4096):
                text = decoder.decode(raw, final=False)
                if text:
                    for line in lines.feed(text):
                        line = line.strip()
                        if line:
                            yield line
            # Flush tail
            tail = lines.flush().strip()
            if tail:
                yield tail

    async def stream_post_raw(
        self,
        url: str,
        json: Any = None,
        headers: dict[str, str] | None = None,
        mode: str = "sse",
        timeout: aiohttp.ClientTimeout | None = None,
        single_attempt: bool = False,
        before_attempt: Callable[[], None] | None = None,
    ) -> AsyncIterator[bytes]:
        r"""POST JSON and stream raw upstream SSE ``bytes`` chunks via ``iter_any()``.

        Shares Phase 1 connection opening and stale keep-alive retry with
        :meth:`stream_post` while avoiding per-frame Python ``SSEParser``
        splitting when the downstream consumer owns a buffer-batched codec.
        Defaults to ``mode="sse"`` (no automatic ``application/json`` NDJSON
        sniffing unless ``mode="auto"`` or ``mode="ndjson"`` is explicitly
        requested).
        """
        session = await self._ensure_session()
        timeout = stream_timeout(timeout)

        max_attempts = 1 if single_attempt else 2
        cm: Any = None
        resp: Any = None
        for attempt, stale in tries(max_attempts):
            if before_attempt is not None:
                try:
                    before_attempt()
                except BaseException as policy_exc:
                    if stale:
                        policy_exc.uncharged_policy_refusal = False  # type: ignore[attr-defined]
                        from routing.routers import AllCircuitsOpenError, TargetUnavailableError

                        if isinstance(policy_exc, TargetUnavailableError) and not isinstance(
                            policy_exc, AllCircuitsOpenError
                        ):
                            raise stale[-1] from policy_exc
                        policy_exc.prior_upstream_error = stale[-1]  # type: ignore[attr-defined]
                    raise
            cm = session.post(url, json=json, headers=headers, timeout=timeout)
            try:
                resp = await cm.__aenter__()
                break
            except (
                aiohttp.ServerDisconnectedError,
                aiohttp.ClientOSError,
                ConnectionResetError,
            ) as err:
                if isinstance(err, aiohttp.ClientConnectorError) or attempt == max_attempts - 1:
                    raise
                stale.append(err)
                from serving.adapters import attempt_context

                ctx = req_ctx.get()
                provider = attempt_context.get_attempt_state().provider or str(
                    ctx.get("provider", "unknown")
                )
                logger.info(
                    "http_retry",
                    extra={
                        "event": "http_retry",
                        "provider": provider,
                        "reason": type(err).__name__,
                        "attempt": attempt + 1,
                    },
                )
                logger.warning(
                    "Stale keep-alive socket on stream_post_raw %s; retrying once",
                    loggable_url(url),
                )

        assert resp is not None and cm is not None
        try:
            if resp.status >= 400:
                error_body = ""
                with suppress(Exception):
                    error_body = await read_error_text(resp)
                raise upstream_status_error(resp, error_body)

            content_type = str(resp.headers.get("Content-Type", "")).lower()
            detected_mode = mode
            if mode == "auto":
                if "text/event-stream" in content_type:
                    detected_mode = "sse"
                elif (
                    "application/x-ndjson" in content_type
                    or "ndjson" in content_type
                    or "application/json" in content_type
                ):
                    detected_mode = "ndjson"
                else:
                    detected_mode = "sse"
            if detected_mode == "sse":
                async for raw in resp.content.iter_any():
                    if raw:
                        yield raw
            else:
                decoder = codecs.getincrementaldecoder("utf-8")("replace")
                lines = _LineSplitter()
                async for raw in resp.content.iter_chunked(4096):
                    text = decoder.decode(raw, final=False)
                    if text:
                        for line in lines.feed(text):
                            line = line.strip()
                            if line:
                                yield f"data: {line}\n\n".encode()
                tail = lines.flush().strip()
                if tail:
                    yield f"data: {tail}\n\n".encode()
        except BaseException as exc:
            await cm.__aexit__(type(exc), exc, exc.__traceback__)
            raise
        else:
            await cm.__aexit__(None, None, None)

    async def request(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
        max_body_bytes: int | None = None,
    ) -> tuple[int, bytes, str]:
        """Send an arbitrary HTTP request and return (status, body, content_type).

        Intended for proxy-style forwarding where we need the raw response.
        ``timeout=None`` falls back to the session default (see json_post).
        The body is read up to *max_body_bytes*, by default
        :data:`MAX_RESPONSE_BODY_BYTES`; a longer one raises
        :class:`UpstreamPayloadTooLarge`.
        """
        session = await self._ensure_session()
        async with session.request(
            method,
            url,
            data=data,
            headers=headers,
            timeout=connect_bounded(timeout) if timeout is not None else _aiohttp_sentinel,
        ) as resp:
            body = await read_body(resp, max_body_bytes)
            content_type = resp.headers.get("content-type", "application/json")
            return resp.status, body, content_type

    async def close(self) -> None:
        """Close the HTTP session."""
        if self._session and not self._session.closed:
            await self._session.close()


def stream_post_validated(
    http: Any,
    *args: Any,
    before_attempt: Callable[[], None],
    **kwargs: Any,
) -> AsyncIterator[str]:
    """Open ``http.stream_post`` with per-attempt validation (compatible with test stubs)."""
    fn = getattr(http, "stream_post", None)
    if getattr(fn, "__func__", None) is AsyncHTTPClient.stream_post:
        return fn(*args, before_attempt=before_attempt, **kwargs)
    before_attempt()
    return fn(*args, **kwargs)


def stream_post_raw_validated(
    http: Any,
    *args: Any,
    before_attempt: Callable[[], None],
    **kwargs: Any,
) -> AsyncIterator[bytes]:
    """Open ``http.stream_post_raw`` with per-attempt validation."""
    fn = getattr(http, "stream_post_raw", None)
    if getattr(fn, "__func__", None) is AsyncHTTPClient.stream_post_raw:
        return fn(*args, before_attempt=before_attempt, **kwargs)
    before_attempt()
    return fn(*args, **kwargs)
