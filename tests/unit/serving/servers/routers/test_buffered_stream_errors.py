"""Errors on a forced stream answered as one JSON body.

With ``force_chat_completions_streaming`` a non-streaming request is streamed
upstream and buffered by ``_streaming_response_with_keepalive``. A failure
reaches it as the session's error frame, whose message is already scrubbed for
the user. The caller has to get that message, as a streaming caller does: an
on-demand model's "queued, retry later" must not turn into a generic error.
"""

from __future__ import annotations

import logging

import pytest
from fastapi import HTTPException

from serving.servers.routers.completions import _streaming_response_with_keepalive


def _error_frame(**error: object) -> dict[str, object]:
    return {"error": {"type": "server_error", **error}}


async def _drain(chunks) -> bytes:
    gen = _streaming_response_with_keepalive(
        chunks, request_id="req_1", model="llama-3.1-8b", request_headers={}
    )
    return b"".join([part async for part in gen])


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_frame_without_a_message_gets_the_generic_one():
    async def _chunks():
        yield _error_frame(code=502)

    with pytest.raises(HTTPException) as caught:
        await _drain(_chunks())

    assert caught.value.status_code == 502
    assert caught.value.detail.startswith("Internal server error")
    assert "req_1" in caught.value.detail


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_code_that_is_not_an_http_status_becomes_a_500():
    async def _chunks():
        yield _error_frame(message="boom (request_id: req_1)", code=42)

    with pytest.raises(HTTPException) as caught:
        await _drain(_chunks())

    assert caught.value.status_code == 500


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "level"), [(400, logging.INFO), (422, logging.INFO), (502, logging.ERROR)]
)
async def test_only_a_failure_that_is_not_the_callers_is_logged_as_an_error(caplog, status, level):
    async def _chunks():
        yield _error_frame(message="refused", code=status)

    with caplog.at_level(logging.INFO), pytest.raises(HTTPException):
        await _drain(_chunks())

    [line] = [r for r in caplog.records if r.getMessage().startswith("Upstream error in stream")]
    assert line.levelno == level
