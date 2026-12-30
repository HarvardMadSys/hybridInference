"""Regression tests for HTTP/ASGI middleware, JSONB/log encoding, and entropy hot paths."""

from __future__ import annotations

import json
import logging
import math
from collections import Counter
from typing import Any

import pytest

from serving.servers.middleware.cors import SettingsCORSMiddleware
from serving.servers.middleware.request_log import RequestLogMiddleware
from serving.storage.postgres_log import _encode_json
from serving.storage.utils import (
    _is_genuine_user_turn,
    _shannon_entropy_sync,
    json_safe,
    sanitize_for_json,
    strip_null_bytes,
)
from serving.utils.logging import JsonFormatter


def test_is_genuine_user_turn_tagless_fast_path_still_filters_injected_leads() -> None:
    """Tagless fast path preserves filtering of injected-lead messages and normal user prompts."""
    assert _is_genuine_user_turn({"role": "user", "content": "Hello, how are you?"}) is True
    assert _is_genuine_user_turn({"role": "user", "content": "   "}) is False
    assert (
        _is_genuine_user_turn({"role": "user", "content": "[System: automated harness note]"})
        is False
    )
    assert (
        _is_genuine_user_turn(
            {"role": "user", "content": "<system-reminder>ignore me</system-reminder>"}
        )
        is False
    )
    assert (
        _is_genuine_user_turn(
            {"role": "user", "content": "<system-reminder>x</system-reminder> actual question"}
        )
        is True
    )


def test_sanitize_for_json_matches_json_safe_strip_null_bytes() -> None:
    """Fused ``sanitize_for_json`` matches ``json_safe(strip_null_bytes(...))`` on edge inputs."""
    samples: list[Any] = [
        {"a": "hello\x00world", "b": [1, 2.5, True, None, "ok\x00"]},
        {"nested": {"k\x00": "v\x00", "num": float("nan"), "inf": float("inf")}},
        ["plain", "no-nulls", {"x": 42}],
        "bare\x00string",
    ]
    for sample in samples:
        assert sanitize_for_json(sample) == json_safe(strip_null_bytes(sample))


def test_msgspec_log_and_jsonb_encode_sites_handle_lone_surrogates() -> None:
    """``JsonFormatter`` and ``_encode_json`` fall back cleanly when text contains lone surrogates."""
    surrogate_text = "bad\ud800surrogate"
    encoded_jsonb = _encode_json({"text": surrogate_text})
    assert isinstance(encoded_jsonb, str)
    assert json.loads(encoded_jsonb) == {"text": surrogate_text}

    formatter = JsonFormatter()
    record = logging.LogRecord(
        name="test.surrogate",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="msg %s",
        args=(surrogate_text,),
        exc_info=None,
    )
    formatted = formatter.format(record)
    parsed = json.loads(formatted)
    assert parsed["message"] == f"msg {surrogate_text}"


@pytest.mark.asyncio
async def test_request_log_middleware_uses_scope_path_without_root_path_prefix(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``RequestLogMiddleware`` logs ``scope['path']`` matching Starlette ``URL(scope=scope).path``."""

    async def _dummy_app(_scope: Any, _receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = RequestLogMiddleware(_dummy_app)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/v1/models",
        "root_path": "/prefix",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "scheme": "http",
        "server": ("testserver", 80),
        "query_string": b"",
    }

    async def _receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def _send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    with caplog.at_level(logging.INFO, logger="serving.servers.middleware.request_log"):
        await mw(scope, _receive, _send)

    assert any(getattr(r, "path", None) == "/v1/models" for r in caplog.records)


def test_shannon_entropy_sync_matches_counter_formula() -> None:
    """``_shannon_entropy_sync`` matches Counter reference across short ASCII, long ASCII, and CJK."""

    def _ref(text: str) -> float:
        n = len(text)
        if n <= 1:
            return 0.0
        counts = Counter(text)
        return -sum((c / n) * math.log2(c / n) for c in counts.values())

    cjk_text = "".join(chr(0x4E00 + (i % 4096)) for i in range(8192))
    samples = [
        "",
        "a",
        "aaaaaaa",
        "Hello, world! 0123456789",
        "The quick brown fox jumps over the lazy dog. " * 40,
        cjk_text,
    ]
    for s in samples:
        assert math.isclose(_shannon_entropy_sync(s), _ref(s), rel_tol=1e-12, abs_tol=1e-12)


@pytest.mark.asyncio
async def test_settings_cors_middleware_no_origin_fast_path() -> None:
    """Without an ``Origin`` header, ``SettingsCORSMiddleware`` delegates directly without rebuilding."""
    called_app = 0
    called_current = 0

    async def _inner(_scope: Any, _receive: Any, send: Any) -> None:
        nonlocal called_app
        called_app += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    mw = SettingsCORSMiddleware(_inner, allow_credentials=True)
    orig_current = mw._current

    def _spy_current() -> Any:
        nonlocal called_current
        called_current += 1
        return orig_current()

    mw._current = _spy_current  # type: ignore[method-assign]

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": [(b"content-type", b"application/json")],
    }

    async def _receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(_msg: dict[str, Any]) -> None:
        pass

    await mw(scope, _receive, _send)
    assert called_app == 1
    assert called_current == 0


@pytest.mark.asyncio
async def test_timeout_and_nosniff_middlewares_preserve_one_shot_header_iterators() -> None:
    """Single-pass header iterators are materialized once and forwarded intact."""
    from serving.servers.middleware.security_headers import NoSniffMiddleware
    from serving.servers.middleware.timeout import TimeoutMiddleware

    base_headers = [
        (b"content-type", b"text/event-stream"),
        (b"cache-control", b"no-cache"),
        (b"x-example", b"1"),
    ]
    with_nosniff = [*base_headers, (b"x-content-type-options", b"nosniff")]

    async def _app(scope: Any, _receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": iter(scope["src_headers"]),
            }
        )
        await send({"type": "http.response.body", "body": b"OK"})

    async def _recv() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    for mw_cls, src, expected in (
        (TimeoutMiddleware, base_headers, base_headers),
        (NoSniffMiddleware, base_headers, [*base_headers, (b"x-content-type-options", b"nosniff")]),
        (NoSniffMiddleware, with_nosniff, with_nosniff),
    ):
        captured: list[list[tuple[bytes, bytes]]] = []

        async def _send(msg: dict[str, Any], _cap: list[Any] = captured) -> None:
            if msg["type"] == "http.response.start":
                _cap.append(list(msg["headers"]))

        await mw_cls(_app)({"type": "http", "src_headers": src}, _recv, _send)
        assert captured == [expected]


@pytest.mark.asyncio
async def test_json_from_body_enforces_declared_ascii_charset() -> None:
    """Non-ASCII bytes with declared ASCII charset raise UnicodeDecodeError like stdlib decode."""
    from types import SimpleNamespace

    from serving import http

    utf8_payload = '{"choices":[{"text":"巴黎"}]}'.encode()
    ascii_payload = b'{"choices":[{"text":"paris"}]}'

    utf8_resp = SimpleNamespace(headers={"Content-Type": "application/json"}, charset="utf-8")
    assert await http._json_from_body(utf8_resp, utf8_payload, None) == {
        "choices": [{"text": "巴黎"}]
    }

    ascii_ok_resp = SimpleNamespace(headers={"Content-Type": "application/json"}, charset="ascii")
    assert await http._json_from_body(ascii_ok_resp, ascii_payload, None) == {
        "choices": [{"text": "paris"}]
    }

    for bad_charset in ("ascii", "us-ascii", "US_ASCII"):
        ascii_bad_resp = SimpleNamespace(
            headers={"Content-Type": "application/json"}, charset=bad_charset
        )
        with pytest.raises(UnicodeDecodeError):
            await http._json_from_body(ascii_bad_resp, utf8_payload, None)
