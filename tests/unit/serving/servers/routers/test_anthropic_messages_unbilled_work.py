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
    claude_code_requests_with_thinking_off,
    claude_code_session_requests,
    record_upstream,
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
    from serving.surfaces.messages import execution as messages_execution

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(
        messages_execution, "_log_rejection", lambda _ctx, _services, **row: rows.append(row)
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
        pytest.param({}, "context-1m-2025-08-07", "`context-1m-2025-08-07`", id="1m-context"),
        pytest.param(
            {"tools": {}},
            "",
            "`tools` must be an array, not an object",
            id="malformed-tools",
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


def _distinct_requests() -> list[Any]:
    """The recorded requests, one of each kind the route tells apart.

    The adapter's own test replays every one of them.
    """
    kinds: dict[Any, Any] = {}
    for name, request in claude_code_session_requests():
        body = request["body"]
        kind = (
            request["answered"]["status"],
            request["path"],
            request["anthropic-beta"],
            body.get("stream"),
            tuple(sorted(body)),
            tuple(sorted({str(tool.get("type")) for tool in body.get("tools", [])})),
            "system" in {message["role"] for message in body["messages"]},
        )
        kinds.setdefault(kind, pytest.param(request, id=name))
    return list(kinds.values())


@pytest.mark.parametrize("recorded", _distinct_requests())
async def test_each_request_of_a_claude_code_session_is_answered_as_it_was(
    anthropic_test_client, upstream, rejections, recorded
):
    """Each kind of request of the recorded sessions, replayed to its path with its headers, in its mode.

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


@STREAMS
@pytest.mark.parametrize("native", [True, False], ids=["output-effort", "gateway-alias"])
async def test_disabled_thinking_with_effort_is_only_native_for_output_config(
    anthropic_test_client, upstream, stream, native
):
    extra = {"output_config": {"effort": "high"}} if native else {"reasoning_effort": "high"}
    body = _body(thinking={"type": "disabled"}, **extra)
    status, raw = await _post(anthropic_test_client, stream, body, {})
    if not native:
        assert status == 400
        assert "invalid_reasoning" in json.loads(raw)["error"]["message"]
        assert not upstream
        return
    assert status == 200, raw[:300]
    (sent,) = upstream
    assert sent["json"]["thinking"] == body["thinking"]
    assert sent["json"]["output_config"] == body["output_config"]


@pytest.mark.parametrize("weight", [1.0, 0.0], ids=["serving", "switched-off"])
@pytest.mark.parametrize(
    "recorded",
    [pytest.param(r, id=name) for name, r in claude_code_requests_with_thinking_off()],
)
async def test_thinking_off_reaches_anthropic_beside_a_translated_endpoint(
    anthropic_test_client, anthropic_compat_router, upstream, rejections, recorded, weight
):
    """The endpoint that serves gets both fields, whatever other endpoints the model has."""
    [(native, _)] = anthropic_compat_router.eligible_adapters(NATIVE_MODEL)
    [(translated, _)] = anthropic_compat_router.eligible_adapters("glm-4.7")
    anthropic_compat_router.register_route(NATIVE_MODEL, [(native, 1.0), (translated, weight)])
    body = {**recorded["body"], "model": NATIVE_MODEL}

    status, raw = await _post(
        anthropic_test_client,
        True,
        body,
        {"anthropic-beta": recorded["anthropic-beta"]},
        recorded["path"],
    )

    assert status == 200, raw[:300]
    (sent,) = upstream
    assert sent["json"]["thinking"] == {"type": "disabled"}
    assert sent["json"]["output_config"] == body["output_config"]
    assert rejections == []
