"""What the Anthropic adapter's streams pass on of an error the provider reports after its 200.

``/v1/messages`` gets the provider's bytes as they came. Only an error is changed, and
only where it repeats the key the request carried. A read may end anywhere, in the
middle of the key as well.
"""

from __future__ import annotations

import pytest

from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.openai_compat import UpstreamStreamError
from serving.adapters.upstream_limiter import UpstreamConcurrencyLimiter, reset_upstream_limiter
from tests.fixtures.anthropic_upstream import (
    STREAM,
    call_native,
    native_body,
    native_config,
    record_upstream,
    sse,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

KEY = native_config().api_key.encode()
STARTED = STREAM[: STREAM.index(b"event: content_block_stop")]
ERROR = b'{"type":"error","error":{"type":"permission_error","message":"' + KEY + b' was refused"}}'


async def _relayed(monkeypatch, *reads: bytes) -> list[bytes]:
    """What ``stream_messages`` yields for a body that arrives as *reads*."""
    record_upstream(monkeypatch, stream=list(reads))
    return await call_native(True, native_body())


def _bytewise(body: bytes) -> list[bytes]:
    return [body[i : i + 1] for i in range(len(body))]


@pytest.mark.parametrize(
    "error",
    [
        b": keepalive\n\nevent: error\ndata: " + ERROR + b"\n\n",
        b"event: error\r\ndata: " + ERROR + b"\r\n\r\n",
        b"data: " + ERROR + b"\nevent: error\n\n",
        b"data: " + ERROR,
    ],
    ids=["event", "crlf", "data-first", "unterminated"],
)
async def test_an_error_event_does_not_repeat_the_key(monkeypatch, error):
    expected = STARTED + error.replace(KEY, b"***")

    for end in range(len(error)):
        relayed = await _relayed(monkeypatch, STARTED + error[:end], error[end:])
        assert b"".join(relayed) == expected, end
    assert b"".join(await _relayed(monkeypatch, STARTED, *_bytewise(error))) == expected


@pytest.mark.parametrize(
    "body",
    [ERROR, b"<p>" + KEY + b" was\n\nrefused</p>", b"refused: " + KEY[:-1]],
    ids=["json", "html", "cut-off"],
)
async def test_a_body_that_is_no_event_stream_does_not_repeat_the_key(monkeypatch, body):
    """Such a body goes on too, whole: a part of the key at its very end is not the key."""
    for end in range(1, len(body)):
        relayed = await _relayed(monkeypatch, body[:end], body[end:])
        assert b"".join(relayed) == body.replace(KEY, b"***"), end


async def test_an_answer_goes_on_read_by_read(monkeypatch):
    """As it came, whatever it says: only an error is searched for the key."""
    body = STREAM.replace(b'"ok"', b'"' + KEY + b'"')
    assert KEY in body

    for end in range(1, len(body)):
        assert await _relayed(monkeypatch, body[:end], body[end:]) == [body[:end], body[end:]]
    assert await _relayed(monkeypatch, *_bytewise(body)) == _bytewise(body)


@pytest.mark.parametrize(
    ("error", "limit", "leaves"),
    [
        ({"type": "rate_limit_error", "message": "slow down"}, 3, False),
        ({"type": "rate_limit_error", "message": "slow down"}, 3, True),
        ({"type": "permission_error", "message": "concurrent request limit reached"}, 3, False),
        ({"type": "overloaded_error", "message": "overloaded"}, 4, False),
    ],
    ids=["429", "429-client-leaves", "403-concurrency", "529"],
)
async def test_an_error_event_counts_as_that_error_for_the_slot(monkeypatch, error, limit, leaves):
    """A refusal after the 200 lowers the key's limit or leaves it; it never earns a probe."""
    limiter = UpstreamConcurrencyLimiter(initial_limit=4, max_limit=8, probe_success_interval=1)
    reset_upstream_limiter(limiter)
    try:
        body = STARTED + sse({"type": "error", "error": error})
        record_upstream(monkeypatch, stream=body)
        stream = AnthropicAdapter(native_config()).stream_messages(native_body(), request_id="r1")
        relayed = b""
        async for chunk in stream:
            relayed += chunk
            # The body is still open, so the slot is still taken.
            assert [state["in_flight"] for state in limiter.snapshot().values()] == [1]
            if leaves:
                await stream.aclose()
        assert relayed == body
        [state] = limiter.snapshot().values()
        assert (state["limit"], state["in_flight"]) == (limit, 0)
    finally:
        reset_upstream_limiter(None)


async def test_a_chat_stream_that_ends_in_an_error_does_not_repeat_the_key(monkeypatch):
    refused = {"type": "permission_error", "message": f"{KEY.decode()} was refused"}
    record_upstream(monkeypatch, stream=STARTED + sse({"type": "error", "error": refused}))
    adapter = AnthropicAdapter(native_config())

    with pytest.raises(UpstreamStreamError) as raised:
        async for _ in adapter.stream_chat_completion([{"role": "user", "content": "hi"}]):
            pass

    assert (raised.value.status, str(raised.value)) == (403, "*** was refused")
