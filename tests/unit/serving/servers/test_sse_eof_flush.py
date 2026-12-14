"""Regression tests for the frame an upstream leaves unterminated at end of body.

SSE delimits frames with a blank line, so the parser cannot know a frame is
complete until it sees one. Providers that close the body right after their last
event used to lose it, and with it the stream's terminal signal -- which the
OpenAI-compatible adapter then reported as
``_INCOMPLETE_STREAM_ERROR``/``stream_exception`` for a generation that had in
fact finished, dragging the endpoint's EWMA availability under the circuit
breaker's floor.
"""

from __future__ import annotations

import pytest

from serving.servers.sse import SSEMessage, SSEParser


@pytest.mark.unit
def test_flush_is_idempotent():
    """A second call has nothing left to give, so it cannot duplicate a frame."""
    parser = SSEParser()
    parser.feed(b"data: [DONE]\n")

    assert parser.flush() == [SSEMessage(data="[DONE]")]
    assert parser.flush() == []


@pytest.mark.unit
def test_flush_does_not_resurrect_a_partial_json_payload_as_valid():
    """A truncated body still reads as truncated downstream.

    The flush deliberately does not judge payloads -- it emits the residue and
    lets the consumer parse it. A half-received frame therefore still fails
    ``json.loads`` in the adapter, which keeps raising for a real truncation.
    """
    import json

    parser = SSEParser()
    parser.feed(b'data: {"choices":[{"delta":{"content":"hel')

    (message,) = parser.flush()
    with pytest.raises(json.JSONDecodeError):
        json.loads(message.data)


@pytest.mark.unit
def test_multibyte_split_across_reads_is_still_buffered_not_replaced():
    """Replacement must not fire for a sequence merely split across chunks."""
    parser = SSEParser()

    assert parser.feed(b'data: {"text":"') == []
    assert parser.feed(b"\xe4\xb8") == []  # first two bytes of '中'
    messages = parser.feed(b'\xad"}\n\n')

    assert messages == [SSEMessage(data='{"text":"中"}')]
