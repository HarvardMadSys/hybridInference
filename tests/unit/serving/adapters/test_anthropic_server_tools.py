"""The native Anthropic passthrough refuses tool work it cannot bill.

``/v1/messages`` on a native Anthropic route forwards the caller's body and
``anthropic-beta`` header. Server tools -- web search, web fetch, code
execution, tool search, the advisor, MCP connectors, Agent Skills -- run on the
provider's servers and are billed per use on top of tokens, and none of it
reached the gateway's billing, which reads only input and output tokens. Such a
request is now a 400 before anything is sent. Tools the client runs itself
(custom tools, bash, the text editor, memory, computer use, browser use) cost
only tokens and pass as before.
"""

from __future__ import annotations

import time
from typing import Any

import aiohttp
import pytest

from serving.adapters.anthropic import ServerToolRefused, refuse_server_tools
from serving.exceptions import scrub_error_for_user
from tests.fixtures.anthropic_upstream import (
    call_native as _call,
    native_body as _body,
    record_upstream,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def upstream(monkeypatch):
    """Record every upstream call; answer each with a minimal message."""
    return record_upstream(monkeypatch)


SERVER_TOOLS = [
    {"type": "web_search_20260209", "name": "web_search"},
    {"type": "web_search_20250305", "name": "web_search", "max_uses": 5},
    {"type": "web_fetch_20260209", "name": "web_fetch"},
    {"type": "code_execution_20260521", "name": "code_execution"},
    {"type": "code_execution_20250825", "name": "code_execution"},
    {"type": "tool_search_tool_regex_20251119", "name": "tool_search_tool_regex"},
    {"type": "advisor_20260301", "name": "advisor", "model": "claude-x"},
    {"type": "mcp_toolset", "mcp_server_name": "docs"},
    # A server tool that does not exist yet is refused too.
    {"type": "browser_20990101", "name": "browser"},
    # A client tool's type is matched whole: one that merely starts like it is another
    # tool, unreviewed.
    {"type": "computer_hosted_20990101", "name": "computer"},
    {"type": "bash_20250124_sandboxed", "name": "bash"},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["messages", "stream_messages"])
@pytest.mark.parametrize("tool", SERVER_TOOLS, ids=lambda tool: tool["type"])
async def test_a_server_tool_is_refused_before_anything_is_sent(upstream, stream, tool):
    custom = {"name": "lookup", "description": "d", "input_schema": {"type": "object"}}

    with pytest.raises(ServerToolRefused) as refused:
        await _call(stream, _body(tools=[custom, tool]))

    assert refused.value.status == 400
    assert f"tools.1: the server tool {tool['type']!r}" in refused.value.message
    assert upstream == []


def _adding(*tools: dict[str, Any]) -> list[dict[str, Any]]:
    """A conversation whose last message adds *tools* (``tool_addition`` blocks)."""
    additions = [{"type": "tool_addition", "tool": tool} for tool in tools]
    return [{"role": "user", "content": "hi"}, {"role": "system", "content": additions}]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["messages", "stream_messages"])
@pytest.mark.parametrize(
    ("tool", "named"),
    [
        pytest.param(
            {
                "type": "tool_definition",
                "definition": {"type": "web_search_20260318", "name": "web_search"},
            },
            "messages.1.content.0.tool.definition: the server tool 'web_search_20260318'",
            id="defined-by-value",
        ),
        # An addition that neither names a tool nor defines one is refused too: what it
        # adds cannot be checked, even when it carries a definition.
        pytest.param(
            {"type": "tool_bundle_20990101", "name": "everything"},
            "messages.1.content.0.tool: a tool addition of type 'tool_bundle_20990101'",
            id="unknown-addition",
        ),
        pytest.param(
            {"definition": {"type": "web_search_20260318", "name": "web_search"}},
            "messages.1.content.0.tool: a tool addition of type None",
            id="addition-without-a-type",
        ),
        pytest.param(
            {"type": "Tool_Definition", "definition": {"name": "t", "input_schema": {}}},
            "messages.1.content.0.tool: a tool addition of type 'Tool_Definition'",
            id="addition-of-another-spelling",
        ),
    ],
)
async def test_a_server_tool_a_message_adds_is_refused(upstream, stream, tool, named):
    """A tool added mid-conversation (beta ``inline-tools-``) is checked as a ``tools`` entry is."""
    body = _body(messages=_adding(tool))

    with pytest.raises(ServerToolRefused) as refused:
        await _call(stream, body, {"anthropic-beta": "inline-tools-2026-09-15"})

    assert refused.value.status == 400
    assert named in refused.value.message
    assert upstream == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["messages", "stream_messages"])
async def test_a_client_tool_a_message_adds_goes_through(upstream, stream):
    lookup = {"name": "lookup", "description": "d", "input_schema": {"type": "object"}}
    other = {"name": "other", "description": "d", "input_schema": {"type": "object"}}
    messages = _adding(
        {"type": "tool_reference", "name": "lookup"},
        {"type": "tool_definition", "definition": other},
    )
    beta = "inline-tools-2026-09-15,mid-conversation-tool-changes-2026-07-01"

    await _call(
        stream,
        _body(tools=[{**lookup, "defer_loading": True}], messages=messages),
        {"anthropic-beta": beta},
    )

    (sent,) = upstream
    assert sent["json"]["messages"] == messages
    assert sent["headers"]["anthropic-beta"] == beta


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["messages", "stream_messages"])
@pytest.mark.parametrize(
    "extra",
    [
        {"mcp_servers": [{"type": "url", "url": "https://mcp.example/sse", "name": "docs"}]},
        {"container": {"skills": [{"type": "anthropic", "skill_id": "pptx"}]}},
    ],
    ids=["mcp_servers", "container"],
)
async def test_mcp_servers_and_containers_are_refused(upstream, stream, extra):
    with pytest.raises(ServerToolRefused, match=f"`{next(iter(extra))}`"):
        await _call(stream, _body(**extra))

    assert upstream == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["messages", "stream_messages"])
@pytest.mark.parametrize(
    "beta",
    [
        "mcp-client-2025-11-20",
        "code-execution-2025-08-25",
        "web-fetch-2025-09-10",
        "advisor-tool-2026-03-01",
        "skills-2025-10-02",
    ],
)
async def test_a_server_tool_beta_is_refused(upstream, stream, beta):
    headers = {"anthropic-beta": f"interleaved-thinking-2025-05-14, {beta}"}

    with pytest.raises(ServerToolRefused, match=beta):
        await _call(stream, _body(), headers)

    assert upstream == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["messages", "stream_messages"])
async def test_client_tools_and_other_betas_go_through_unchanged(upstream, stream):
    tools = [
        {"name": "lookup", "description": "d", "input_schema": {"type": "object"}},
        {"type": "custom", "name": "other", "input_schema": {"type": "object"}},
        {"type": "bash_20250124", "name": "bash"},
        {"type": "text_editor_20250728", "name": "str_replace_based_edit_tool"},
        {"type": "memory_20250818", "name": "memory"},
        {"type": "computer_toolset_20260801"},
        {"type": "computer_20251124", "name": "computer", "display_width_px": 1024},
        # Browser use drives a browser the caller runs: a client tool, as computer use is.
        {"type": "browser_toolset_20260801"},
    ]
    beta = "claude-code-20250219,interleaved-thinking-2025-05-14,context-management-2025-06-27"

    await _call(stream, _body(tools=tools), {"anthropic-beta": beta})

    (sent,) = upstream
    assert sent["json"]["tools"] == tools
    assert sent["headers"]["anthropic-beta"] == beta


def test_the_refusal_reaches_the_caller_as_an_invalid_request():
    """``/v1/messages`` maps the status and keeps the message; the breaker skips a 400."""
    from serving.servers.routers.anthropic_messages import _map_upstream_status

    with pytest.raises(ServerToolRefused) as refused:
        refuse_server_tools(_body(tools=[{"type": "web_search_20260209"}]), None)

    assert isinstance(refused.value, aiohttp.ClientResponseError)
    assert _map_upstream_status(refused.value.status) == (400, "invalid_request_error")
    message = scrub_error_for_user(refused.value, "req_1", 400)
    assert message.startswith("tools.0: the server tool 'web_search_20260209' is not available")
    assert str(refused.value).startswith("400, message=")


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        (_body(tools=[{"type": "web_search_" + " " * 16_000}]), None),
        (_body(), {"anthropic-beta": "mcp-client-" + " x" * 8_000}),
    ],
    ids=["tool type", "beta"],
)
def test_a_long_tool_type_or_beta_is_named_by_its_start(body, headers):
    """The type and the beta are the caller's text: the refusal quotes their start only.

    Quoted whole, a type of 16,000 spaces came back in the message and was
    scrubbed on the event loop in time quadratic in its length.
    """
    with pytest.raises(ServerToolRefused) as refused:
        refuse_server_tools(body, headers)

    assert len(refused.value.message) < 250
    started = time.thread_time()
    shown = scrub_error_for_user(refused.value, "req_1", 400)
    assert time.thread_time() - started < 0.2
    assert "is not available through this gateway" in shown
