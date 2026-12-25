"""The fast JSON codecs on the request path read and write what ``json`` does."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest
from starlette.requests import Request

from serving.http import _dump_json
from serving.servers.request_body import decode_json_body

pytestmark = pytest.mark.unit

DEEP = "[" * 300 + "]" * 300


def _request(body: bytes) -> Request:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)


def _same(left: Any, right: Any) -> bool:
    """Equal in value, type and key order, with NaN equal to itself."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return list(left) == list(right) and all(_same(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(map(_same, left, right))
    if isinstance(left, float) and math.isnan(left):
        return math.isnan(right)
    return left == right


@pytest.mark.parametrize(
    "value",
    [
        {
            "text": 'quotes " \\ / and \n\t\x00\x1f\x7f',
            "nested": [{"a": None}, [], {}, True, False],
        },
        {"text": "é 中文 \u2028 \ufeff \U0001f600"},
        [0, -1, 2**63, -(2**64), 10**300],
        [0.1, -0.0, 1e-7, 1e16, 5e-324, 1.7976931348623157e308],
        [math.nan, math.inf, -math.inf],
        "a lone \ud800 surrogate",
        json.loads(DEEP),
    ],
)
def test_an_upstream_body_holds_what_json_dumps_writes(value: Any) -> None:
    sent = _dump_json(value)

    assert isinstance(sent, bytes)
    assert _same(json.loads(sent), json.loads(json.dumps(value)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        b'{"a": 1, "b": 2, "a": 3}',
        b"[0, -0.0, 1e400, 1E5, 123456789012345678901234567890, 0.1]",
        b"[NaN, Infinity, -Infinity]",
        '{"text": "é 中文 \\u4e2d \\ud83d\\ude00"}'.encode(),
        b'{"text": "a lone \\ud800 surrogate"}',
        b"\xef\xbb\xbf{}",
        '{"a": 1}'.encode("utf-16"),
        DEEP.encode(),
        b" \n1\t",
    ],
)
async def test_a_request_body_reads_as_json_loads_reads_it(raw: bytes) -> None:
    assert _same(await decode_json_body(_request(raw)), json.loads(raw))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw", [b"", b"{", b"[1,]", b"{'a': 1}", b"01", b'"\t"', b"True", b"9" * 4301, b'{"a": "\xff"}']
)
async def test_a_request_body_json_loads_refuses_is_refused(raw: bytes) -> None:
    with pytest.raises(ValueError):
        json.loads(raw)
    with pytest.raises(ValueError):
        await decode_json_body(_request(raw))
