"""Direct contracts for public routing telemetry and streaming helpers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from routing.streaming import has_non_empty_content
from routing.telemetry import failed_attempt

_KEYED_URL = (
    "https://generativelanguage.example.com/v1beta/models/m:generateContent?key=not-a-real-key"
)


def _adapter(
    *,
    provider: object = "openai",
    base_url: str = "https://api.example.com/v1",
    endpoint_id: object | None = "openai:api.example.com:443",
) -> SimpleNamespace:
    return SimpleNamespace(
        config=SimpleNamespace(
            provider=provider,
            base_url=base_url,
            endpoint_id=endpoint_id,
        )
    )


def test_failed_attempt_uses_canonical_endpoint_identity():
    adapter = _adapter(endpoint_id=None)

    assert failed_attempt(adapter, ValueError("bad request")) == {
        "provider": "openai",
        "endpoint_id": "openai",
        "error_type": "ValueError",
        "error": "bad request",
    }


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (ValueError(f"fetch failed for {_KEYED_URL} (500)"), "fetch failed for (500)"),
        (
            ValueError("Bearer sk-test-abcdefghijklmnopqrstuvwxyz refused"),
            "Bearer [REDACTED] refused",
        ),
        (ValueError(_KEYED_URL), "ValueError"),
        (ConnectionResetError(), "ConnectionResetError"),
    ],
)
def test_failed_attempt_keeps_its_error_as_operators_are_shown_it(exc, error):
    """The request log keeps every attempt, so no URL, query or key is kept."""
    assert failed_attempt(None, exc)["error"] == error


def test_failed_attempt_keeps_the_start_of_a_long_error():
    attempt = failed_attempt(None, RuntimeError("upstream said " + "x" * 100_000))

    assert attempt["error"].startswith("upstream said x")
    assert len(attempt["error"]) <= 500


@pytest.mark.parametrize(
    "chunk",
    [
        {"choices": []},
        {"choices": [{"delta": {}}]},
        {"choices": [{"delta": {"content": ""}}]},
        {"choices": [{"delta": {"tool_calls": []}}]},
        "data: [DONE]\n\n",
    ],
)
def test_has_non_empty_content_rejects_protocol_only_chunks(chunk):
    assert has_non_empty_content(chunk) is False


@pytest.mark.parametrize(
    "delta",
    [
        {"content": "hello"},
        {"reasoning_content": "thinking"},
        {"reasoning": "thinking"},
        {"thinking": "thinking"},
        {"tool_calls": [{"id": "call-1"}]},
    ],
)
def test_has_non_empty_content_accepts_supported_delta_fields(delta):
    chunk = {"choices": [{"delta": delta}]}

    assert has_non_empty_content(chunk) is True


@pytest.mark.parametrize(
    "chunk",
    [
        object(),
        "not-sse",
        "data: {malformed-json}\n\n",
        b"data: \xff\n\n",
    ],
)
def test_has_non_empty_content_is_conservative_for_unknown_or_invalid_chunks(chunk):
    assert has_non_empty_content(chunk) is True


@pytest.mark.parametrize(
    ("chunk", "expected"),
    [
        (
            b'data: {"type":"message\\u005fstart","message":{"id":"m1"}}\n\n',
            False,
        ),
        (b'data: {"type":"message_stop"}\n\n', False),
        (b'data: {"type":"ping"}\n\n', False),
        (b'data: {"type":"error","error":{"type":"api_error","message":"boom"}}\n\n', False),
        (
            b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
            False,
        ),
        (
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":""}}\n\n',
            False,
        ),
        (
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n',
            True,
        ),
        (
            b'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"f"}}\n\n',
            True,
        ),
        # OpenAI raw SSE bytes without event: stay conservatively True.
        (b'data: {"id":"chatcmpl-1","choices":[{"delta":{"content":"hi"}}]}\n\n', True),
    ],
)
def test_has_non_empty_content_classifies_data_only_anthropic_sse_chunks(chunk, expected):
    assert has_non_empty_content(chunk) is expected
