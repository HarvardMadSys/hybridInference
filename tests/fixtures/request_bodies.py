"""Request bodies that probe the bound on a body's JSON values, and a decode recorder.

Shared by the tests of ``serving.protocols.request_limits`` and of the routes
and dependencies that check it before decoding a body.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from starlette.requests import Request

from serving.protocols import request_limits
from serving.servers import request_body

if TYPE_CHECKING:
    import pytest


def with_too_many_values(body: dict[str, Any]) -> bytes:
    """*body* as JSON, with a ``pad`` of more small values than a body may hold.

    Valid JSON of about 1.5 MB, well under the request body limit: a list of
    zeros, each after a comma, which counts two.
    """
    count = request_limits.MAX_BODY_VALUES // 2 + 1
    head = json.dumps(body)[:-1].encode()  # without its closing brace
    return head + (b", " if body else b"") + b'"pad": [' + b"0," * count + b"0]}"


def text_of_too_many_values() -> str:
    """JSON text for one tool call: an object of more small values than a body may hold."""
    count = request_limits.MAX_BODY_VALUES // 2 + 1
    return '{"pad": [' + "0," * count + "0]}"


def record_decodes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The name of the decoder, for each decode of a request body from now on.

    Every reader of an inference request's body decodes it through
    ``decode_json_body``, which calls ``from_json``, and ``Request.json`` for what
    that refuses, at most once a request each. It keeps the result, or the
    failure, for the next reader.
    """
    decoded: list[str] = []
    fast, original = request_body.from_json, Request.json

    def recording_from_json(raw: bytes, **options: Any) -> Any:
        decoded.append("from_json")
        return fast(raw, **options)

    async def recording_json(self: Request) -> Any:
        decoded.append("Request.json")
        return await original(self)

    monkeypatch.setattr(request_body, "from_json", recording_from_json)
    monkeypatch.setattr(Request, "json", recording_json)
    return decoded
