"""``/v1/messages`` refuses work it cannot bill before dispatch, streamed or not.

The native Anthropic passthrough refuses what the provider bills beyond the
token counts the gateway charges (``serving.adapters.anthropic``). The route
asks the same question before it claims the endpoint, so a streamed request is
answered with a real 400 rather than an error event inside a stream that has
already said 200, and the refusal is logged as one. Nothing reaches the provider.
What Claude Code sends, replayed from its recorded requests, reaches it unchanged,
the review of tool calls that an auto-mode session asks for included, and the
review's results come back as the provider sent them.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from serving.adapters.anthropic_translator import normalize_inline_system
from serving.servers.routers import anthropic_messages
from tests.fixtures.anthropic_upstream import (
    MESSAGE,
    claude_code_requests,
    claude_code_session_requests,
    claude_code_sessions,
    record_upstream,
    sse,
)
from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

pytestmark = pytest.mark.asyncio

NATIVE_MODEL = "claude-opus-4.7"

STREAMS = pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])


@pytest.fixture
def upstream(monkeypatch):
    """Record every upstream call; answer each with a minimal message."""
    return record_upstream(monkeypatch)


@pytest.fixture
def rejections(monkeypatch):
    """The rejection rows the route asks for."""
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(
        anthropic_messages, "_log_rejection", lambda _ctx, _services, **row: rows.append(row)
    )
    return rows


async def _post(
    client,
    stream: bool,
    body: dict[str, Any],
    headers: dict[str, str],
    path: str = "/v1/messages",
):
    """POST *body* to *path*; return the status and the response body, read to the end."""
    headers = {"x-api-key": ANTHROPIC_TEST_API_KEY, **headers}
    if not stream:
        response = await client.post(path, json=body, headers=headers)
        return response.status_code, response.content
    async with client.stream("POST", path, json={**body, "stream": True}, headers=headers) as (
        response
    ):
        return response.status_code, b"".join([chunk async for chunk in response.aiter_bytes()])


def _body(**extra: Any) -> dict[str, Any]:
    return {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
        **extra,
    }


@STREAMS
@pytest.mark.parametrize(
    ("extra", "beta", "named"),
    [
        pytest.param(
            {"context_management": {"edits": [{"type": "compact_20260112"}]}},
            "compact-2026-01-12",
            "the edit 'compact_20260112'",
            id="compaction",
        ),
        pytest.param(
            {"fallbacks": [{"model": "claude-opus-4-6"}]},
            "server-side-fallback-2026-07-01",
            "`fallbacks`",
            id="fallbacks",
        ),
        pytest.param({"speed": "fast"}, "", "`speed` 'fast'", id="fast-mode"),
        pytest.param({"inference_geo": "us"}, "", "`inference_geo` 'us'", id="us-inference"),
        pytest.param(
            {
                "system": [
                    {
                        "type": "text",
                        "text": "s",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ]
            },
            "",
            "`system.0.cache_control.ttl` '1h'",
            id="one-hour-cache",
        ),
        pytest.param({}, "context-1m-2025-08-07", "`context-1m-2025-08-07`", id="1m-context"),
        pytest.param(
            {"safeguards": [{"type": "content_review"}]},
            "dangerous-tool-use-2026-09-03",
            "`safeguards.0`: the review 'content_review'",
            id="another-review",
        ),
        pytest.param(
            {"context_management": [{"type": "clear_tool_uses_20250919"}]},
            "",
            "`context_management` must be an object, not an array",
            id="malformed-context-management",
        ),
        pytest.param(
            {"tools": {}},
            "",
            "`tools` must be an array, not an object",
            id="malformed-tools",
        ),
        pytest.param(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "hi"},
                            {
                                "type": "tool_addition",
                                "tool": {"type": "tool_definition", "definition": "Bash"},
                            },
                        ],
                    }
                ]
            },
            "",
            "`messages.0.content.1.tool.definition` must be an object, not a string",
            id="malformed-tool-definition",
        ),
        pytest.param(
            {"system": [{"type": "text", "text": "s", "cache_control": "ephemeral"}]},
            "",
            "`system.0.cache_control` must be an object, not a string",
            id="malformed-cache-marker",
        ),
        pytest.param(
            {"tools": [{"type": "web_search_20260209", "name": "web_search"}]},
            "",
            "the server tool 'web_search_20260209'",
            id="server-tool",
        ),
    ],
)
async def test_unbilled_work_is_refused_with_a_400_before_dispatch(
    anthropic_test_client, upstream, rejections, stream, extra, beta, named
):
    headers = {"anthropic-beta": f"claude-code-20250219,{beta}"} if beta else {}

    status, raw = await _post(anthropic_test_client, stream, _body(**extra), headers)

    assert status == 400, raw[:300]
    error = json.loads(raw)["error"]
    assert error["type"] == "invalid_request_error"
    assert named in error["message"]
    assert upstream == []
    (row,) = rejections
    assert row["status_code"] == 400
    assert row["error_code"] == "invalid_request"
    assert row["reason"] == error["message"]


@STREAMS
@pytest.mark.parametrize(("name", "recorded"), sorted(claude_code_requests().items()))
async def test_a_claude_code_request_reaches_the_provider(
    anthropic_test_client, upstream, rejections, stream, name, recorded
):
    """A request Claude Code sent, replayed to the path and with the headers it used.

    Its model is replaced by the Anthropic name of the test app's native route. It
    reaches the provider as the route forwards every request: unchanged, but for the
    ``role: "system"`` messages it moves out of ``messages`` (``normalize_inline_system``).
    """
    body = {**recorded["body"], "model": "claude-opus-4-7", "stream": stream}
    headers = {
        "anthropic-version": recorded["anthropic-version"],
        "anthropic-beta": recorded["anthropic-beta"],
    }

    status, raw = await _post(anthropic_test_client, stream, body, headers, recorded["path"])

    assert status == 200, raw[:300]
    (sent,) = upstream
    assert sent["headers"]["anthropic-beta"] == recorded["anthropic-beta"]
    assert sent["json"] == normalize_inline_system(body)
    assert rejections == []


@pytest.mark.parametrize(
    "recorded", [pytest.param(request, id=name) for name, request in claude_code_session_requests()]
)
async def test_each_request_of_a_claude_code_session_is_answered_as_it_was(
    anthropic_test_client, upstream, rejections, recorded
):
    """Every request of a recorded session, replayed to its path with its headers, in its mode.

    Its model is replaced by the Anthropic name of the test app's native route. The
    request Claude Code saw refused is refused with the same 400, body and message,
    and logged as a rejection; every other request reaches the provider as the
    route forwards any request (``normalize_inline_system``).
    """
    body = {**recorded["body"], "model": "claude-opus-4-7"}
    headers = {
        "anthropic-version": recorded["anthropic-version"],
        "anthropic-beta": recorded["anthropic-beta"],
    }
    answered = recorded["answered"]

    status, raw = await _post(
        anthropic_test_client, bool(body.get("stream")), body, headers, recorded["path"]
    )

    if answered["status"] == 400:
        assert status == 400
        assert json.loads(raw) == {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": answered["message"]},
        }
        assert upstream == []
        (row,) = rejections
        assert row["reason"] == answered["message"]
        return
    assert status == 200, raw[:300]
    (sent,) = upstream
    assert sent["headers"]["anthropic-beta"] == recorded["anthropic-beta"]
    assert sent["json"] == normalize_inline_system(body)
    assert rejections == []


@STREAMS
async def test_a_refusal_and_its_log_line_show_the_callers_text_escaped(
    anthropic_test_client, upstream, rejections, caplog, stream
):
    """A field name of the caller's own cannot write lines or terminal controls into the log."""
    forged = "x\n2026-12-10 ERROR forged line\x1b[2J\u202e"
    body = _body(**{forged: 1})

    with caplog.at_level(logging.WARNING, logger=anthropic_messages.__name__):
        status, raw = await _post(anthropic_test_client, stream, body, {})

    assert status == 400
    message = json.loads(raw)["error"]["message"]
    assert message.startswith(f"{forged!r} is not available through this gateway")
    assert message.isprintable()
    (logged,) = [
        record.getMessage()
        for record in caplog.records
        if "Refused before dispatch" in record.getMessage()
    ]
    assert logged.endswith(message)
    assert logged.isprintable()
    assert upstream == []


#: The first request of a recorded auto-mode session: it asks for the review.
_ASKING = claude_code_sessions()["2.1.341-auto-print-claude-opus-5-5"]["requests"][0]
#: The review's results, as a provider would return them. Their content is the
#: provider's and Claude Code's: the gateway does not read it, so any will do.
_RESULTS = [{"type": "dangerous_tool_use", "results": "as the provider sent them"}]
#: A tool call, whose ID the review's results refer to.
_TOOL_CALL = {"type": "tool_use", "id": "toolu_reviewed", "name": "Bash", "input": {"c": "ls"}}
#: The answer to that request, with the tool call and the review's results.
_REVIEWED = {
    **MESSAGE,
    "content": [_TOOL_CALL],
    "stop_reason": "tool_use",
    "safeguard_results": _RESULTS,
}
#: The same answer, streamed: the results on ``message_delta``.
_REVIEWED_EVENTS = [
    {
        "type": "message_start",
        "message": {**_REVIEWED, "content": [], "stop_reason": None, "safeguard_results": None},
    },
    {"type": "content_block_start", "index": 0, "content_block": {**_TOOL_CALL, "input": {}}},
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": json.dumps(_TOOL_CALL["input"])},
    },
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use", "stop_sequence": None},
        "usage": {"output_tokens": 1},
        "safeguard_results": _RESULTS,
    },
    {"type": "message_stop"},
]


def _events(raw: bytes) -> list[dict[str, Any]]:
    """The JSON of each ``data:`` line of a streamed answer."""
    return [
        json.loads(line[len(b"data: ") :])
        for line in raw.splitlines()
        if line.startswith(b"data: ") and line != b"data: [DONE]"
    ]


@STREAMS
async def test_the_review_of_tool_calls_and_its_results_go_through_unchanged(
    anthropic_test_client, monkeypatch, rejections, stream
):
    """Claude Code asks for the review; the provider's verdicts come back to it as sent.

    Anthropic runs the review as part of the request, at no charge, and returns its
    verdicts in ``safeguard_results``, which refer to the response's tool calls by
    their IDs. Neither the results nor an ID is dropped or rewritten on the way.
    """
    upstream = record_upstream(monkeypatch, message=_REVIEWED, stream=sse(*_REVIEWED_EVENTS))
    body = {**_ASKING["body"], "model": "claude-opus-4-7", "stream": stream}
    headers = {
        "anthropic-version": _ASKING["anthropic-version"],
        "anthropic-beta": _ASKING["anthropic-beta"],
    }

    status, raw = await _post(anthropic_test_client, stream, body, headers, _ASKING["path"])

    assert status == 200, raw[:300]
    (sent,) = upstream
    assert sent["json"]["safeguards"] == _ASKING["body"]["safeguards"]
    assert sent["headers"]["anthropic-beta"] == _ASKING["anthropic-beta"]
    if stream:
        assert _events(raw) == _REVIEWED_EVENTS
    else:
        answer = json.loads(raw)
        assert answer["safeguard_results"] == _RESULTS
        assert answer["content"] == [_TOOL_CALL]
    assert rejections == []
