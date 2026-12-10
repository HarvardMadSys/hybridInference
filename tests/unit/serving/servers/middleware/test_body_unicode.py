"""A request body with text that is not valid Unicode is a 400, never a 500.

JSON lets a string hold a ``\\ud800`` escape, half of a UTF-16 surrogate pair
without the other half, and ``json.loads`` decodes it, as it does the bytes such
a half takes in UTF-8, into a lone surrogate: a ``str`` UTF-8 cannot encode. A
field without a character constraint kept it until something encoded it -- a
password hash, the error response that repeats a model name, PostgreSQL -- and
the request failed there with a 500. ``RequestBodyUnicodeMiddleware`` refuses
such a body before a route has all of it, in the envelope of the path, and
passes every other body, a pair written as two escapes included, untouched.
"""

from __future__ import annotations

import json
import logging
import random
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from routing.routers import FixedRouter
from serving.batch.admission import has_invalid_unicode
from serving.servers.app import create_app
from serving.servers.auth import verify_api_key
from serving.servers.deps import AppServices
from serving.servers.middleware.body_limit import EXEMPT_PATHS
from serving.servers.middleware.body_unicode import (
    INVALID_UNICODE_DETAIL,
    UNJUDGED_PATHS,
    RequestBodyUnicodeMiddleware,
    holds_lone_surrogate,
)

if TYPE_CHECKING:
    from starlette.types import Message, Receive, Scope, Send

# --- What counts as a lone surrogate -----------------------------------------

#: Bodies and whether ``json.loads`` decodes each to a string with a lone
#: surrogate in it.
BODIES = {
    "a lone high escape": (b'{"a": "x\\ud800y"}', True),
    "a lone low escape": (b'{"a": "\\udfff"}', True),
    "a lone escape in a key": (b'{"k\\udbff": 1}', True),
    "a high escape before another high one": (b'{"a": "\\ud800\\ud800\\udc00"}', True),
    "a low escape after a pair": (b'{"a": "\\ud800\\udc00\\udc00"}', True),
    "a high escape before an escaped backslash": (b'{"a": "\\ud800\\\\udc00"}', True),
    "a high escape after an escaped backslash": (b'{"a": "\\\\\\ud800"}', True),
    "the bytes of a surrogate": (b'{"a": "\xed\xa0\x80"}', True),
    "the bytes of a pair": (b'{"a": "\xed\xa0\xbd\xed\xb8\x80"}', True),
    "an escaped pair": (b'{"a": "\\ud83d\\ude00"}', False),
    "an escaped pair in capitals": (b'{"a": "\\uD83D\\uDE00"}', False),
    "an emoji in UTF-8": ('{"a": "\U0001f600"}'.encode(), False),
    "Hangul next to the surrogates": ('{"a": "힣한 \\ud7ff"}'.encode(), False),
    "an escaped backslash before text": (b'{"a": "\\\\ud800"}', False),
    "other escapes": (b'{"a": "\\u00e9\\u4f60\\n\\"\\/"}', False),
    "a lone escape in UTF-16": ('{"a": "\\ud800"}'.encode("utf-16-le"), True),
    "a lone surrogate in UTF-16": ('{"a": "\udc00"}'.encode("utf-16", "surrogatepass"), True),
    "a pair in UTF-16": ('{"a": "\\ud83d\\ude00\U0001f600"}'.encode("utf-16-be"), False),
    "a lone surrogate in UTF-32": ('{"a": "\ud800"}'.encode("utf-32", "surrogatepass"), True),
    "an emoji in UTF-32": ('{"a": "\U0001f600"}'.encode("utf-32-le"), False),
    "a byte-order mark before a lone escape": (b'\xef\xbb\xbf{"a": "\\ud800"}', True),
}


@pytest.mark.parametrize(("body", "lone"), BODIES.values(), ids=BODIES.keys())
def test_a_lone_surrogate_is_found_as_json_decodes_it(body: bytes, lone: bool) -> None:
    assert has_invalid_unicode(json.loads(body)) is lone
    assert holds_lone_surrogate(body) is lone


#: Pieces of JSON string content: plain text, escapes of every kind, runs of
#: backslashes, and escapes of each half of a pair.
_PIECES = ["a", " ", "\\\\", '\\"', "\\n", "\\/", "é", "한", "\U0001f600", "\\u00e9", "\\uE000"]


def _piece(rng: random.Random) -> str:
    def escape(low: int, high: int) -> str:
        return (rng.choice(["\\u%04x", "\\u%04X"])) % rng.randint(low, high)

    draw = rng.random()
    if draw < 0.45:
        return rng.choice(_PIECES)
    if draw < 0.6:
        return escape(0xD800, 0xDBFF)
    if draw < 0.75:
        return escape(0xDC00, 0xDFFF)
    if draw < 0.85:
        return escape(0xD800, 0xDBFF) + escape(0xDC00, 0xDFFF)
    if draw < 0.9:
        return rng.choice(["\ud800", "\udfff"])  # Sent as it is, not escaped.
    return "\\" * rng.randint(1, 5) + "ud83d"[: rng.randint(1, 5)]


def test_the_judgement_agrees_with_json_on_random_bodies() -> None:
    """On thousands of bodies, in every encoding ``json`` reads, it agrees with ``json``."""
    rng = random.Random(20261210)
    checked = 0
    for _ in range(20_000):
        key = "".join(_piece(rng) for _ in range(rng.randint(0, 2)))
        text = "".join(_piece(rng) for _ in range(rng.randint(0, 6)))
        encoding = rng.choice(["utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-32-be"])
        body = f'{{"k{key}": ["{text}"]}}'.encode(encoding, "surrogatepass")
        try:
            decoded = json.loads(body)
        except ValueError:
            continue  # Not JSON: the route refuses it either way.
        checked += 1
        assert holds_lone_surrogate(body) is has_invalid_unicode(decoded), body
    assert checked > 10_000


def test_valid_text_is_never_taken_for_a_lone_surrogate() -> None:
    rng = random.Random(7)
    alphabet = [chr(code) for code in range(0x20, 0x3000, 7)] + [
        "퟿",
        "",
        "￿",
        "\U00010000",
        "\U0001f600",
        "\U0010ffff",
        "\\",
        '"',
    ]
    for _ in range(2_000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        document = {text: [text, {"k": text}]}
        for body in (
            json.dumps(document).encode(),
            json.dumps(document, ensure_ascii=False).encode(),
            json.dumps(document, ensure_ascii=False).encode("utf-16"),
        ):
            assert not holds_lone_surrogate(body), body


# --- The middleware, as a body arrives ----------------------------------------


class _Reader:
    """An application that reads the whole body, then answers 200 with it.

    Told the client went away, it answers 499 instead, or raises, as an
    application that cannot read the body might.
    """

    def __init__(self, *, raise_on_disconnect: bool = False, answer_first: bool = False) -> None:
        self.handed: list[Message] = []
        self.raise_on_disconnect = raise_on_disconnect
        self.answer_first = answer_first

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.answer_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        body = b""
        while True:
            message = await receive()
            self.handed.append(message)
            if message["type"] == "http.disconnect":
                if self.raise_on_disconnect:
                    raise RuntimeError("the client went away")
                if not self.answer_first:
                    await send({"type": "http.response.start", "status": 499, "headers": []})
                await send({"type": "http.response.body", "body": b"gone"})
                return
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        if not self.answer_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})


async def _send_through(
    app: _Reader,
    chunks: list[bytes],
    *,
    path: str = "/v1/chat/completions",
    content_type: bytes | None = b"application/json",
    application: Any = None,
    client_gone: bool = False,
) -> list[Message]:
    """Send *chunks* as one request through the middleware; what the client got.

    *application* is what the scope names as the application, whose
    ``HTTPException`` handler answers a refusal. With *client_gone*, nothing
    can be sent to the client.
    """
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": path,
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", content_type)] if content_type else [],
    }
    if application is not None:
        scope["app"] = application
    incoming = [
        {"type": "http.request", "body": chunk, "more_body": i < len(chunks) - 1}
        for i, chunk in enumerate(chunks)
    ]
    sent: list[Message] = []

    async def receive() -> Message:
        return incoming.pop(0) if incoming else {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if client_gone:
            raise OSError("the client went away")
        sent.append(message)

    await RequestBodyUnicodeMiddleware(app)(scope, receive, send)
    return sent


def _status(sent: list[Message]) -> int:
    (start,) = [m for m in sent if m["type"] == "http.response.start"]
    return start["status"]


def _body(sent: list[Message]) -> bytes:
    return b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


LONE = b'{"model": "m", "messages": [{"role": "user", "content": "hi \\ud800 there"}]}'
PAIR = b'{"model": "m", "messages": [{"role": "user", "content": "hi \\ud83d\\ude00 there"}]}'
RAW = '{"model": "m", "content": "hi \ud800 there"}'.encode("utf-8", "surrogatepass")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [LONE, RAW], ids=["escape", "bytes"])
async def test_a_lone_surrogate_split_across_chunks_is_refused_wherever_the_split(
    body: bytes,
) -> None:
    for cut in range(1, len(body)):
        app = _Reader()
        sent = await _send_through(app, [body[:cut], body[cut:]])

        assert _status(sent) == 400, cut
        assert json.loads(_body(sent)) == {"detail": INVALID_UNICODE_DETAIL}
        # The application never had the whole body: it was told the client left.
        assert app.handed[-1] == {"type": "http.disconnect"}
        assert b"".join(m.get("body", b"") for m in app.handed) == body[:cut]


@pytest.mark.asyncio
async def test_a_pair_split_across_chunks_reaches_the_application_whole() -> None:
    for cut in range(1, len(PAIR)):
        app = _Reader()
        sent = await _send_through(app, [PAIR[:cut], PAIR[cut:]])

        assert _status(sent) == 200, cut
        assert _body(sent) == PAIR
        assert [m["body"] for m in app.handed] == [PAIR[:cut], PAIR[cut:]]


@pytest.mark.asyncio
async def test_a_body_in_one_chunk_is_judged_too() -> None:
    assert _status(await _send_through(_Reader(), [LONE])) == 400
    assert _status(await _send_through(_Reader(), [PAIR])) == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    [
        b"text/plain",
        b"application/x-www-form-urlencoded",
        b"multipart/form-data; boundary=x",
        None,
    ],
    ids=["text", "form", "multipart", "none"],
)
async def test_a_body_is_judged_whatever_type_it_declares(content_type: bytes | None) -> None:
    """The inference routes decode a body as JSON whatever its declared type."""
    sent = await _send_through(_Reader(), [LONE], content_type=content_type)

    assert _status(sent) == 400


def test_the_routes_that_check_their_own_bodies_are_the_batch_routes_and_the_history_ingest():
    """Each answers a lone surrogate in its own contract; see their own tests."""
    assert sorted(UNJUDGED_PATHS) == sorted({*EXEMPT_PATHS, "/internal/alert-history/events"})


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(UNJUDGED_PATHS))
async def test_the_routes_that_check_their_own_bodies_are_left_to_do_it(path: str) -> None:
    sent = await _send_through(_Reader(), [LONE], path=path)

    assert _status(sent) == 200


@pytest.mark.asyncio
async def test_what_the_application_answers_after_the_refusal_is_discarded() -> None:
    sent = await _send_through(_Reader(), [LONE[:10], LONE[10:]])

    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert _status(sent) == 400
    assert b"gone" not in _body(sent)


@pytest.mark.asyncio
async def test_an_application_that_fails_on_the_refused_body_raises_nothing() -> None:
    sent = await _send_through(_Reader(raise_on_disconnect=True), [LONE])

    assert _status(sent) == 400


@pytest.mark.asyncio
async def test_a_response_already_begun_is_not_answered_again() -> None:
    """The application sees the client go away; no second response is sent."""
    app = _Reader(answer_first=True)
    sent = await _send_through(app, [LONE])

    assert _status(sent) == 200
    assert app.handed[-1] == {"type": "http.disconnect"}


async def _failing_handler(request: Any, exc: HTTPException) -> Any:
    raise RuntimeError("the error handler failed")


#: An application whose ``HTTPException`` handler fails.
_FAILING_HANDLER = SimpleNamespace(exception_handlers={HTTPException: _failing_handler})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("/v1/chat/completions", {"message": INVALID_UNICODE_DETAIL, "code": 400}),
        ("/v1/messages", {"type": "invalid_request_error", "message": INVALID_UNICODE_DETAIL}),
    ],
    ids=["gateway", "anthropic"],
)
async def test_the_refusal_is_sent_even_when_the_error_handler_fails(
    caplog, path: str, error: dict[str, Any]
) -> None:
    """Built here in the handler's shape for its path, so the client is answered anyway."""
    app = _Reader()
    sent = await _send_through(app, [LONE], path=path, application=_FAILING_HANDLER)

    assert _status(sent) == 400
    assert json.loads(_body(sent))["error"].items() >= error.items()
    assert app.handed[-1] == {"type": "http.disconnect"}
    assert "request_body_invalid_unicode: the error handler failed" in [
        record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
    ]


@pytest.mark.asyncio
async def test_a_refusal_that_cannot_be_sent_is_a_warning_not_the_applications_error(
    caplog,
) -> None:
    """The application is still told the client went away; nothing it answers is sent."""
    app = _Reader()
    sent = await _send_through(app, [LONE], client_gone=True)

    assert sent == []
    assert app.handed[-1] == {"type": "http.disconnect"}
    assert "request_body_invalid_unicode: the 400 was not sent" in [
        record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
    ]


# --- Through the application: the routes that answered 500 ------------------


@pytest.fixture
def client() -> TestClient:
    """The real application, with no model, no account and every caller let in."""
    app = create_app()
    settings = MagicMock()
    settings.get_bool = AsyncMock(return_value=False)
    accounts = MagicMock()
    accounts.get_user_by_email = AsyncMock(return_value=None)
    accounts.get_user_by_login_name = AsyncMock(return_value=None)
    accounts.record_login_event = AsyncMock()
    app.state.services = AppServices(
        router=FixedRouter(),
        db_logger=None,
        log_store=None,
        runtime_settings=settings,
        operational_store=accounts,
    )
    app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "u-caller",
        "user_name": "caller",
        "role": "admin",
        "authenticated": True,
        "quota_remaining_cost_usd": 100.0,
        "is_admin": True,
    }
    return TestClient(app, raise_server_exceptions=False)


def _post(client: TestClient, path: str, body: str, content_type: str = "application/json") -> Any:
    """POST *body*, JSON text with escapes written as ``\\u``, exactly as given."""
    return client.post(path, content=body.encode(), headers={"content-type": content_type})


@pytest.mark.parametrize(
    "content_type",
    ["application/json", "multipart/form-data; boundary=x"],
    ids=["json", "declared-multipart"],
)
def test_a_model_name_that_is_not_valid_unicode_is_a_400_on_chat_completions(
    client, content_type: str
) -> None:
    """The 404 repeating the name could not be encoded: a 500.

    The route reads its body as JSON whatever type the request declares.
    """
    resp = _post(
        client,
        "/v1/chat/completions",
        '{"model": "m\\ud800", "messages": [{"role": "user", "content": "hi"}]}',
        content_type,
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["message"] == INVALID_UNICODE_DETAIL
    assert resp.json()["error"]["code"] == 400


def test_a_model_name_that_is_not_valid_unicode_is_a_400_on_messages(client) -> None:
    resp = _post(
        client,
        "/v1/messages",
        '{"model": "m\\udfff", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}',
    )

    assert resp.status_code == 400
    assert resp.json() == {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": INVALID_UNICODE_DETAIL},
    }


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages"])
def test_a_model_name_with_an_escaped_pair_is_read_as_before(client, path: str) -> None:
    resp = _post(
        client,
        path,
        '{"model": "m\\ud83d\\ude00", "max_tokens": 5, '
        '"messages": [{"role": "user", "content": "hi"}]}',
    )

    assert resp.status_code == 404
    assert "m\U0001f600" in resp.text


def test_a_password_that_is_not_valid_unicode_is_a_400(client) -> None:
    """Hashing it to compare could not encode it: a 500, for any name."""
    resp = _post(
        client, "/auth/login", '{"email": "lone@example.com", "password": "pass\\ud800word"}'
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["message"] == INVALID_UNICODE_DETAIL


def test_a_password_with_an_escaped_pair_is_checked_as_before(client) -> None:
    resp = _post(
        client, "/auth/login", '{"email": "pair@example.com", "password": "pass\\ud83d\\ude00word"}'
    )

    assert resp.status_code == 401
