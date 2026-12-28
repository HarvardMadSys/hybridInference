r"""Refuse a request body whose text is not valid Unicode with 400, before a route reads it.

JSON lets a string hold a ``\u`` escape of one half of a UTF-16 surrogate pair
(U+D800 to U+DFFF) without the other half, and Python's decoder accepts the
three bytes such a half would take in UTF-8 as well. Either decodes to a lone
surrogate: a ``str`` that UTF-8 cannot encode. A field without a character
constraint keeps one, and the request then fails wherever its text is next
encoded -- sent to PostgreSQL as text, stored as ``jsonb`` (which refuses the
escape), hashed as a password, or repeated in an error response. Each of those
was an unhandled 500, which the failed-request alerts count.

This middleware watches a body as the route reads it and reads no more of it
than the route does. It joins the chunks the route was handed into one body,
to judge it whole, only when one of them holds the start of a surrogate escape
or a surrogate's bytes, or the body is not UTF-8. Before the route has the last
of a body that holds a lone surrogate anywhere, a key included, it answers 400
through the application's ``HTTPException`` handler, so in the shape an
``HTTPException`` gets on that path: Anthropic's error on the Anthropic
surfaces, the gateway's error everywhere else. That holds on a route that
shapes its other errors itself, too, and a field with a length or pattern
constraint, which pydantic answered with 422 ``string_unicode``, now gets this
400 instead. The route is then told the client went away, and whatever it
answers is discarded, as :mod:`~serving.servers.middleware.body_limit` does
past its limit. A pair written as two escapes, which is how JSON writes an
emoji or any other character past U+FFFF, decodes to that one character and
passes, like all other text.

A body is judged as ``json.loads`` decodes it: the routes that read a body
themselves decode it that way whatever type the request declares, multipart
included, so the type is not consulted. Only the routes in
:data:`UNJUDGED_PATHS` are not judged: each checks the text of its body itself
and answers in its own contract. The batch routes do it with
``serving.batch.admission.has_invalid_unicode``: the file uploads store their
bytes unread, the lines of an input file are checked when a batch is created
from it, which lists the lines at fault and refuses the whole batch, and an
inline batch create refuses its whole body with a 400 of its own. The
gateway's two multipart routes, the Files upload and the console's source-file
upload, are among them. The alert-history ingest answers a 422 that names each
event at fault, so that its source drops only those events.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from fastapi import HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse

from serving.servers.middleware.body_limit import (
    _ANTHROPIC_PATH_PREFIXES,
    EXEMPT_PATHS,
    _route_path,
)
from serving.servers.middleware.error import _build_error_response
from serving.servers.middleware.exception_handler import _http_exception_handler
from serving.utils.errors import categorize_exception
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = get_logger(__name__)

#: What a request is told when its body holds a lone surrogate. Its first
#: sentence is what the batch create route says of its own body.
INVALID_UNICODE_DETAIL = (
    "Request body holds a string that is not valid Unicode. It has a lone "
    "surrogate, such as a \\ud800 escape without the other half of its pair; "
    "remove it and try again."
)

_HIGH = r"[dD][89abAB][0-9a-fA-F]{2}"
_LOW = r"[dD][c-fC-F][0-9a-fA-F]{2}"
#: A ``\u`` escape of a surrogate that ``json`` does not join into a pair: a
#: high half that no low half follows, or a low half that no high half precedes.
#: Matched once each escaped backslash is blanked out, so a backslash it starts
#: with starts an escape.
_LONE_ESCAPE = rf"\\u(?:{_HIGH}(?!\\u{_LOW})|{_LOW}(?<!\\u{_HIGH}\\u{_LOW}))"
_LONE_ESCAPE_BYTES = re.compile(_LONE_ESCAPE.encode("ascii"))
_LONE_ESCAPE_TEXT = re.compile(_LONE_ESCAPE)
#: The first two of the three bytes a surrogate takes in UTF-8's scheme. Valid
#: UTF-8 never holds them; ``json`` decodes them anyway ("surrogatepass").
_SURROGATE_BYTES = re.compile(rb"\xed[\xa0-\xbf]")
#: A surrogate left in text decoded from UTF-16 or UTF-32, where a valid pair
#: has become the one character it stands for.
_SURROGATE_TEXT = re.compile(r"[\ud800-\udfff]")
#: The start of a surrogate escape, paired or not: with the surrogate bytes,
#: what a body must hold for a lone surrogate to be possible in it.
_SURROGATE_ESCAPE_START = re.compile(rb"\\u[dD][89a-fA-F]")
#: How many bytes of one chunk such a start can take before the next begins.
_OVERLAP = 3
#: The encodings ``json`` reads as UTF-8, a byte-order mark aside.
_UTF8 = frozenset({"utf-8", "utf-8-sig"})

#: The routes whose bodies are not judged here, because each checks the text
#: of its body itself and answers in its own contract: the batch routes
#: (:data:`~serving.servers.middleware.body_limit.EXEMPT_PATHS`), and the
#: alert-history ingest, whose 422 names each event at fault.
UNJUDGED_PATHS: frozenset[str] = frozenset({*EXEMPT_PATHS, "/internal/alert-history/events"})


def holds_lone_surrogate(body: bytes) -> bool:
    r"""Whether *body*, decoded as ``json.loads`` decodes it, holds a lone surrogate.

    ``json.loads`` reads UTF-8, or UTF-16 or UTF-32 when the first bytes say
    so, lets a lone surrogate through, and joins every escaped pair. In a JSON
    document a backslash starts an escape, and an escaped backslash takes the
    next one with it: once each of those pairs is blanked out, a ``\u`` that
    is left starts an escape. A body that is not JSON is judged as if it were;
    its route refuses it either way.
    """
    encoding = json.detect_encoding(body)
    if encoding in _UTF8:
        if _SURROGATE_BYTES.search(body):
            return True
        return _LONE_ESCAPE_BYTES.search(body.replace(b"\\\\", b"__")) is not None
    try:
        text = body.decode(encoding, "surrogatepass")
    except UnicodeDecodeError:
        # Not text in its own encoding: the route's decoding refuses it.
        return False
    if _SURROGATE_TEXT.search(text):
        return True
    return _LONE_ESCAPE_TEXT.search(text.replace("\\\\", "__")) is not None


async def _noop_send() -> None:
    return None


def _is_plain_utf8_head(head: bytes) -> bool:
    """Fast-path UTF-8 detection for ordinary ASCII-leading JSON bodies."""
    if len(head) >= 2 and 0 < head[0] < 0x80 and 0 < head[1] < 0x80:
        return True
    return json.detect_encoding(head) in _UTF8


def _may_hold_surrogate(data: bytes) -> bool:
    """Whether *data* holds the start of a surrogate escape or a surrogate's bytes."""
    if b"\\u" in data and _SURROGATE_ESCAPE_START.search(data):
        return True
    return not data.isascii() and _SURROGATE_BYTES.search(data) is not None


def _judged(scope: Scope) -> bool:
    """Whether a request's body is judged: any but one of :data:`UNJUDGED_PATHS`."""
    return _route_path(scope) not in UNJUDGED_PATHS


def _plain_refusal(path: str, refusal: HTTPException) -> JSONResponse:
    """The 400 in the shape the application's handler gives it, built without that handler."""
    if path.startswith(_ANTHROPIC_PATH_PREFIXES):
        content = {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": INVALID_UNICODE_DETAIL},
        }
    else:
        content = _build_error_response(
            INVALID_UNICODE_DETAIL, code=400, typ=categorize_exception(refusal)
        )
    return JSONResponse(content, status_code=400)


async def _refuse(scope: Scope, receive: Receive, send: Send) -> None:
    """Send the 400 the application answers a refused body with, as any ``HTTPException``.

    Should that handler fail, the same 400 is built here instead, so the client
    is answered either way.
    """
    app = scope.get("app")
    handler = _http_exception_handler(app) if app is not None else http_exception_handler
    refusal = HTTPException(status_code=400, detail=INVALID_UNICODE_DETAIL)
    try:
        response = await handler(Request(scope), refusal)
    except Exception:
        logger.warning("request_body_invalid_unicode: the error handler failed", exc_info=True)
        response = _plain_refusal(_route_path(scope), refusal)
    await response(scope, receive, send)


class RequestBodyUnicodeMiddleware:
    """Answer 400 for a request body with a lone surrogate; pass everything else through."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Judge one HTTP request's body as the application reads it."""
        if scope["type"] != "http" or not _judged(scope):
            await self.app(scope, receive, send)
            return

        # The chunks the application was handed, held only until the last one
        # arrives; the application holds the same objects.
        chunks: list[bytes] = []
        head = b""
        tail = b""
        suspect = False
        finished = False
        refused = False
        answered = False
        response_started = False

        async def judged_receive() -> Message:
            nonlocal head, tail, suspect, finished, refused, answered
            if refused:
                return {"type": "http.disconnect"}
            message = await receive()
            if finished or message["type"] != "http.request":
                return message
            chunk = message.get("body", b"")
            if chunk:
                chunks.append(chunk)
                if len(head) < 4:
                    head = (head + chunk)[:4]
                if not suspect:
                    # A start the previous chunk ended in the middle of, too.
                    suspect = _may_hold_surrogate(chunk) or (
                        bool(tail) and _may_hold_surrogate(tail + chunk[:_OVERLAP])
                    )
                tail = (tail + chunk[-_OVERLAP:])[-_OVERLAP:]
            if message.get("more_body", False):
                return message
            finished = True
            body = b"".join(chunks) if suspect or not _is_plain_utf8_head(head) else b""
            chunks.clear()
            if not body or not holds_lone_surrogate(body):
                return message
            refused = True
            logger.warning(
                "request_body_invalid_unicode",
                extra={"path": _route_path(scope), "method": scope.get("method")},
            )
            if not response_started:
                # Claimed before the first await, so nothing the application
                # sends from here on can interleave with this response.
                answered = True
                try:
                    await _refuse(scope, receive, send)
                except Exception:
                    # Sending failed, most likely because the client is gone.
                    # The failure is this middleware's, not the application's.
                    logger.warning(
                        "request_body_invalid_unicode: the 400 was not sent", exc_info=True
                    )
            # The last chunk is never handed on: the application sees the
            # client go away before it has the whole body.
            return {"type": "http.disconnect"}

        def guarded_send(message: Message) -> Awaitable[None]:
            nonlocal response_started
            if answered:
                return _noop_send()
            if message["type"] == "http.response.start":
                response_started = True
            return send(message)

        try:
            await self.app(scope, judged_receive, guarded_send)
        except Exception:
            if not answered:
                raise
            # The application failed on the body it was refused; the client
            # already has its answer.
            logger.debug("request_body_invalid_unicode: application error after 400", exc_info=True)
