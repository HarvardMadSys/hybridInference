"""A request's JSON body is decoded once, its failure kept, and released by its handler.

Each reader decoded the body again when the first decode failed -- the
concurrency gate, an experiment's copy, the handler -- since Starlette keeps a
decoded body but not a failure. And a stream's request kept its body, the
bytes and the decoded value, for as long as the stream ran: three free
accounts' held streams kept 1.3 GiB.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import ClientDisconnect, Request

from serving.servers import request_body
from serving.servers.request_body import decode_json_body, take_json_body
from tests.fixtures.request_bodies import record_decodes, with_too_many_values

pytestmark = pytest.mark.unit

PATH = "/v1/chat/completions"


def _request(body: bytes | None) -> Request:
    """A POST of *body*, or one whose client went away before sending any (None)."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": PATH,
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
    }
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent or body is None:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


@pytest.mark.asyncio
async def test_every_reader_gets_the_one_decoded_body(monkeypatch: pytest.MonkeyPatch) -> None:
    decoded = record_decodes(monkeypatch)
    request = _request(b'{"model": "m"}')

    first = await decode_json_body(request)
    second = await decode_json_body(request)

    assert first == {"model": "m"}
    assert second is first
    assert decoded == [PATH]


@pytest.mark.asyncio
async def test_a_body_that_is_not_json_fails_every_reader_and_is_decoded_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = b'{"model": "m", "pad": [[], [], ['
    with pytest.raises(json.JSONDecodeError) as direct:
        json.loads(raw)
    decoded = record_decodes(monkeypatch)
    request = _request(raw)

    errors = []
    for _ in range(3):
        with pytest.raises(json.JSONDecodeError) as caught:
            await decode_json_body(request)
        errors.append(caught.value)

    assert decoded == [PATH]
    expected = direct.value
    for error in errors:
        assert (error.msg, error.pos, error.lineno, error.colno) == (
            expected.msg,
            expected.pos,
            expected.lineno,
            expected.colno,
        )
        assert str(error) == str(expected)
    # Raised afresh each time: one exception raised again would grow its
    # traceback with every reader, and keep their frames.
    assert len({id(error) for error in errors}) == 3


@pytest.mark.asyncio
async def test_a_body_that_is_not_utf8_fails_every_reader_and_is_decoded_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoded = record_decodes(monkeypatch)
    request = _request(b'{"model": "\xff"}')

    for _ in range(2):
        with pytest.raises(ValueError, match="not valid JSON: UnicodeDecodeError"):
            await decode_json_body(request)

    assert decoded == [PATH]


@pytest.mark.asyncio
async def test_a_body_of_too_many_values_is_counted_once_and_never_decoded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoded = record_decodes(monkeypatch)
    counted: list[int] = []
    count = request_body.body_values_problem

    def counting(raw: bytes) -> str | None:
        counted.append(len(raw))
        return count(raw)

    monkeypatch.setattr(request_body, "body_values_problem", counting)
    request = _request(with_too_many_values({"model": "m"}))

    for _ in range(2):
        with pytest.raises(HTTPException) as caught:
            await decode_json_body(request)
        assert caught.value.status_code == 413
        assert caught.value.detail["error"]["type"] == "request_too_large"

    assert len(counted) == 1
    assert decoded == []


@pytest.mark.asyncio
async def test_a_body_that_cannot_be_read_is_not_kept() -> None:
    """The client went away: nothing was read, so there is no failure to keep."""
    request = _request(None)

    with pytest.raises(ClientDisconnect):
        await decode_json_body(request)

    assert not hasattr(request, "_json")
    assert not hasattr(request, "_json_body_failure")


@pytest.mark.asyncio
async def test_the_handler_takes_the_body_and_leaves_the_request_no_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoded = record_decodes(monkeypatch)
    request = _request(b'{"model": "m", "pad": [1, 2, 3]}')
    await decode_json_body(request)  # the concurrency gate's read

    body = await take_json_body(request)

    assert body == {"model": "m", "pad": [1, 2, 3]}
    assert decoded == [PATH]
    assert request._body == b""
    assert request._json is None
    assert await request.body() == b""
