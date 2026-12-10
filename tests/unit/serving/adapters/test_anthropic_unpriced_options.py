"""The native Anthropic passthrough refuses options billed beyond the tokens it charges.

``/v1/messages`` on a native Anthropic route forwards the caller's body and
``anthropic-beta`` header, and billing reads four counts from the response --
input, output, cache reads and cache writes -- each at the route's one price for
its class. Compaction and server-side fallbacks run further model calls, reported
only in ``usage.iterations``; fast mode, US-only inference, a one-hour cache and
the 1M-context beta are billed at a multiple of the route's prices. All of it was
forwarded, so a caller could spend far beyond their quota at the operator's
expense. Such a request is now a 400 before anything is sent, and so is any field,
context edit or beta not known to cost only the tokens billing reads: a beta passes
only as a reviewed family and its date, never as a longer name that starts with
one. The requests here are the ones Claude Code 2.1.42 and 2.1.341 were recorded
sending (``CLAUDE_CODE_REQUESTS``): their betas, cache markers with the default
lifetime and the context edits that only clear content pass. In auto mode, 2.1.341
also asks for the provider's review of its tool calls (the ``safeguards`` field,
with a ``dangerous-tool-use-`` beta), which the provider runs at no charge: it
passes unchanged, as every request of the sessions recorded shows
(``test_anthropic_claude_code_sessions``). Another kind of review, or anything in
a review but its kind and the context it reads, is refused.
"""

from __future__ import annotations

from typing import Any

import pytest

from serving.adapters.anthropic import ServerToolRefused
from tests.fixtures.anthropic_upstream import (
    call_native,
    claude_code_betas,
    claude_code_requests,
    claude_code_sessions,
    native_body,
    record_upstream,
)

pytestmark = pytest.mark.unit

STREAMS = pytest.mark.parametrize("stream", [False, True], ids=["messages", "stream_messages"])

LONG_CACHE = {"type": "ephemeral", "ttl": "1h"}

#: A tool call and the turn before it, so a ``tool_result`` can answer it.
TOOL_TURN: list[dict[str, Any]] = [
    {"role": "user", "content": "run it"},
    {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"cmd": "ls"}}],
    },
]

#: A web fetch's result as a later request replays it: its ``content`` is an object
#: holding the fetched document, here marked for an hour's cache.
_WEB_FETCH_RESULT: dict[str, Any] = {
    "type": "web_fetch_tool_result",
    "tool_use_id": "srvtoolu_1",
    "content": {
        "type": "web_fetch_result",
        "url": "https://example.com/",
        "content": {
            "type": "document",
            "source": {"type": "text", "media_type": "text/plain", "data": "page"},
            "cache_control": LONG_CACHE,
        },
    },
}
#: A tool search's result, whose ``content`` is an object listing tool references.
_TOOL_SEARCH_RESULT: dict[str, Any] = {
    "type": "tool_search_tool_result",
    "tool_use_id": "srvtoolu_1",
    "content": {
        "type": "tool_search_tool_search_result",
        "tool_references": [
            {"type": "tool_reference", "tool_name": "lookup", "cache_control": LONG_CACHE}
        ],
    },
}


def _server_tool_turn(result: dict[str, Any]) -> list[dict[str, Any]]:
    """A conversation that replays a server tool's call and *result*, then asks on."""
    return [
        {"role": "user", "content": "look it up"},
        {
            "role": "assistant",
            "content": [
                {"type": "server_tool_use", "id": "srvtoolu_1", "name": "x", "input": {}},
                result,
            ],
        },
        {"role": "user", "content": "and then?"},
    ]


@pytest.fixture
def upstream(monkeypatch):
    """Record every upstream call; answer each with a minimal message."""
    return record_upstream(monkeypatch)


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(
    ("extra", "named"),
    [
        pytest.param(
            {"context_management": {"edits": [{"type": "compact_20260112"}]}},
            "`context_management.edits.0`: the edit 'compact_20260112'",
            id="compaction-edit",
        ),
        pytest.param(
            {
                "context_management": {
                    "edits": [
                        {"type": "clear_tool_uses_20250919"},
                        {"type": "compact_20260112", "trigger": {"type": "input_tokens"}},
                    ]
                }
            },
            "`context_management.edits.1`: the edit 'compact_20260112'",
            id="compaction-after-a-clearing-edit",
        ),
        pytest.param(
            {"context_management": {"edits": [{"type": "summarize_20990101"}]}},
            "`context_management.edits.0`: the edit 'summarize_20990101'",
            id="unknown-edit",
        ),
        pytest.param(
            {"context_management": {"edits": [], "compaction": {"enabled": True}}},
            "`context_management.compaction`",
            id="context-management-option",
        ),
        pytest.param(
            {"compaction": {"trigger": {"type": "input_tokens", "value": 150000}}},
            "`compaction` is not available",
            id="compaction-field",
        ),
        pytest.param({"fallbacks": "default"}, "`fallbacks` is not available", id="fallbacks"),
        pytest.param(
            {"fallbacks": [{"model": "claude-y"}]},
            "`fallbacks` is not available",
            id="fallback-models",
        ),
        pytest.param({"speed": "fast"}, "`speed` 'fast' is not available", id="fast-mode"),
        pytest.param(
            {"inference_geo": "us"}, "`inference_geo` 'us' is not available", id="us-inference"
        ),
        # A service tier the gateway has not reviewed may be priced otherwise.
        pytest.param(
            {"service_tier": "priority"},
            "`service_tier` 'priority' is not available",
            id="unknown-service-tier",
        ),
        # A strategy is matched whole: one named like a clearing edit is not one.
        pytest.param(
            {"context_management": {"edits": [{"type": "clear_tool_uses_and_compact_20990101"}]}},
            "`context_management.edits.0`: the edit 'clear_tool_uses_and_compact_20990101'",
            id="edit-named-like-a-clearing-edit",
        ),
        # A field the gateway has not reviewed is refused, a billable one to come included.
        pytest.param(
            {"premium_feature": {"enabled": True}},
            "`premium_feature` is not available",
            id="unknown-field",
        ),
    ],
)
async def test_an_option_billed_beyond_the_tokens_is_refused_before_anything_is_sent(
    upstream, stream, extra, named
):
    with pytest.raises(ServerToolRefused) as refused:
        await call_native(stream, native_body(**extra))

    assert refused.value.status == 400
    assert named in refused.value.message
    assert upstream == []


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(
    ("extra", "path"),
    [
        pytest.param({"cache_control": LONG_CACHE}, "cache_control", id="top-level"),
        pytest.param(
            {"system": [{"type": "text", "text": "s", "cache_control": LONG_CACHE}]},
            "system.0.cache_control",
            id="system",
        ),
        pytest.param(
            {
                "system": [
                    {"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": "t", "cache_control": LONG_CACHE},
                ]
            },
            "system.1.cache_control",
            id="second-marker",
        ),
        pytest.param(
            {
                "tools": [
                    {"name": "t", "input_schema": {"type": "object"}, "cache_control": LONG_CACHE}
                ]
            },
            "tools.0.cache_control",
            id="tool",
        ),
        pytest.param(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "hi", "cache_control": LONG_CACHE}],
                    }
                ]
            },
            "messages.0.content.0.cache_control",
            id="message",
        ),
        pytest.param(
            {
                "messages": [
                    *TOOL_TURN,
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu_1",
                                "content": [
                                    {"type": "text", "text": "r", "cache_control": LONG_CACHE}
                                ],
                            }
                        ],
                    },
                ]
            },
            "messages.2.content.0.content.0.cache_control",
            id="tool-result",
        ),
        pytest.param(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "document",
                                "source": {
                                    "type": "content",
                                    "content": [
                                        {"type": "text", "text": "d", "cache_control": LONG_CACHE}
                                    ],
                                },
                            }
                        ],
                    }
                ]
            },
            "messages.0.content.0.source.content.0.cache_control",
            id="document",
        ),
        pytest.param(
            {
                "messages": [
                    {"role": "user", "content": "hi"},
                    {
                        "role": "system",
                        "content": [
                            {
                                "type": "tool_addition",
                                "tool": {
                                    "type": "tool_definition",
                                    "definition": {
                                        "name": "t",
                                        "input_schema": {"type": "object"},
                                        "cache_control": LONG_CACHE,
                                    },
                                },
                            }
                        ],
                    },
                ]
            },
            "messages.1.content.0.tool.definition.cache_control",
            id="tool-added-by-value",
        ),
        pytest.param(
            {
                "messages": [
                    {"role": "user", "content": "hi"},
                    {
                        "role": "system",
                        "content": [
                            {
                                "type": "tool_addition",
                                "tool": {
                                    "type": "tool_reference",
                                    "name": "t",
                                    "cache_control": LONG_CACHE,
                                },
                            }
                        ],
                    },
                ]
            },
            "messages.1.content.0.tool.cache_control",
            id="tool-added-by-reference",
        ),
        # A block whose content is an object rather than a list of blocks: a web fetch
        # result holds a document, a tool search result its tool references.
        pytest.param(
            {"messages": _server_tool_turn(_WEB_FETCH_RESULT)},
            "messages.1.content.1.content.content.cache_control",
            id="web-fetch-result",
        ),
        pytest.param(
            {"messages": _server_tool_turn(_TOOL_SEARCH_RESULT)},
            "messages.1.content.1.content.tool_references.0.cache_control",
            id="tool-search-result",
        ),
    ],
)
async def test_a_cache_lifetime_above_five_minutes_is_refused_wherever_it_is_marked(
    upstream, stream, extra, path
):
    with pytest.raises(ServerToolRefused) as refused:
        await call_native(stream, native_body(**extra))

    assert refused.value.status == 400
    assert f"`{path}.ttl` '1h' is not available" in refused.value.message
    assert upstream == []


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(
    "beta",
    [
        "compact-2026-01-12",
        "server-side-fallback-2026-07-01",
        "fast-mode-2026-02-01",
        "extended-cache-ttl-2025-04-11",
        "context-1m-2025-08-07",
        # A beta the gateway has not reviewed is refused, a billable one to come included.
        "premium-feature-2099-01-01",
        "mid-conversation-premium-2099-01-01",
        # A beta passes as a reviewed family and its date, nothing longer: a name that
        # starts with a reviewed family's is another feature, unreviewed. Claude Code
        # 2.1.341 carries the last one.
        "context-management-compaction-2099-01-01",
        "prompt-caching-premium-2099-01-01",
        "claude-code-anything-2099-01-01",
        "effort-latest",
        "claude-code-side-query-2026-09-29",
        "dangerous-tool-use-premium-2099-01-01",
    ],
)
async def test_a_beta_billed_beyond_the_tokens_is_refused(upstream, stream, beta):
    """The refusal opens as Anthropic's API refuses a beta, so Claude Code drops the beta."""
    headers = {"anthropic-beta": f"claude-code-20250219, {beta}"}

    with pytest.raises(ServerToolRefused) as refused:
        await call_native(stream, native_body(), headers)

    assert refused.value.status == 400
    assert refused.value.message.startswith(
        f"Unexpected value(s) `{beta}` for the `anthropic-beta` header: the beta is not "
        "available through this gateway"
    )
    assert upstream == []


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(
    ("header", "shown"),
    [
        # An item that is not a plain name is shown escaped, as Python writes a string.
        pytest.param(
            "claude-code-20250219 context-1m-2025-08-07",
            "'claude-code-20250219 context-1m-2025-08-07'",
            id="space",
        ),
        pytest.param(
            "claude-code-20250219;context-1m-2025-08-07",
            "'claude-code-20250219;context-1m-2025-08-07'",
            id="semicolon",
        ),
        pytest.param(
            "effort-2025-11-24,claude-code-20250219\tcontext-1m-2025-08-07",
            "'claude-code-20250219\\tcontext-1m-2025-08-07'",
            id="tab",
        ),
        pytest.param("CONTEXT-1M-2025-08-07", "`CONTEXT-1M-2025-08-07`", id="capitals"),
    ],
)
async def test_betas_are_told_apart_by_commas_only(upstream, stream, header, shown):
    """Two betas run together are one item, which names no reviewed beta."""
    with pytest.raises(ServerToolRefused) as refused:
        await call_native(stream, native_body(), {"anthropic-beta": header})

    assert refused.value.message.startswith(
        f"Unexpected value(s) {shown} for the `anthropic-beta` header"
    )
    assert upstream == []


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(
    "beta",
    [
        "effort-2025-11-24",
        "task-budgets-2026-03-13",
        "thinking-display-updates-2026-08-18",
        "thinking-binding-controls-2026-08-01",
        "mid-conversation-output-config-2026-07-01",
        "mid-conversation-system-2026-04-07",
        "mid-conversation-system-clear-at-2026-08-21",
        "mid-conversation-tool-changes-2026-07-01",
        "inline-tools-2026-09-15",
        "fallback-credit-2026-07-01",
        "redact-thinking-2026-02-12",
        "cache-diagnosis-2026-04-07",
        "prompt-caching-scope-2026-01-05",
        # Thinking is billed as output tokens however it is turned on, and a count of
        # the thinking tokens only reports how many of them were thinking.
        "adaptive-thinking-2026-01-28",
        "thinking-token-count-2026-05-13",
        # A later version of a reviewed feature.
        "effort-2099-01-01",
        # Claude Code's auto mode: a mark on each main request, and the review of its
        # tool calls that the ``safeguards`` field describes, run at no charge.
        "afk-mode-2026-01-31",
        "dangerous-tool-use-2026-09-03",
    ],
)
async def test_a_beta_billed_as_the_tokens_it_uses_goes_through(upstream, stream, beta):
    await call_native(stream, native_body(), {"anthropic-beta": beta})

    (sent,) = upstream
    assert sent["headers"]["anthropic-beta"] == beta


@pytest.mark.asyncio
@STREAMS
async def test_the_beta_header_is_read_whatever_its_case(upstream, stream):
    with pytest.raises(ServerToolRefused, match="fast-mode-2026-02-01"):
        await call_native(stream, native_body(), {"Anthropic-Beta": "fast-mode-2026-02-01"})

    assert upstream == []


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(("sent_by", "header"), sorted(claude_code_betas().items()))
async def test_every_beta_header_claude_code_was_seen_sending_goes_through(
    upstream, stream, sent_by, header
):
    """Each ``anthropic-beta`` header Claude Code sent by default, for each model tried."""
    await call_native(stream, native_body(), {"anthropic-beta": header})

    (sent,) = upstream
    assert sent["headers"]["anthropic-beta"] == header


#: The review of tool calls as Claude Code 2.1.341 asked for it, in the first
#: request of an auto-mode session.
_REVIEW: list[dict[str, Any]] = claude_code_sessions()["2.1.341-auto-print-claude-opus-5-5"][
    "requests"
][0]["body"]["safeguards"]
#: The header that asks for it, with the other betas of that request.
_REVIEW_BETAS: str = claude_code_sessions()["2.1.341-auto-print-claude-opus-5-5"]["requests"][0][
    "anthropic-beta"
]


@pytest.mark.asyncio
@STREAMS
async def test_the_review_of_tool_calls_goes_through_unchanged(upstream, stream):
    """The provider runs it as part of the request, at no charge; nothing is billed for it.

    Its verdicts come back in the response's ``safeguard_results``, which the
    passthrough returns as the provider sent it.
    """
    assert [review["type"] for review in _REVIEW] == ["dangerous_tool_use"]
    assert "dangerous-tool-use-2026-09-03" in _REVIEW_BETAS.split(",")

    await call_native(stream, native_body(safeguards=_REVIEW), {"anthropic-beta": _REVIEW_BETAS})

    (sent,) = upstream
    assert sent["json"]["safeguards"] == _REVIEW
    assert sent["headers"]["anthropic-beta"] == _REVIEW_BETAS


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(
    ("safeguards", "refusal"),
    [
        pytest.param(
            [{"type": "content_review"}],
            "`safeguards.0`: the review 'content_review' is not available through this gateway, "
            "which forwards only the review of tool calls (`dangerous_tool_use`).",
            id="another-kind",
        ),
        pytest.param(
            [{"type": "dangerous_tool_use"}, {"classifier_context": {}}],
            "`safeguards.1`: the review None is not available through this gateway, which "
            "forwards only the review of tool calls (`dangerous_tool_use`).",
            id="no-kind",
        ),
        pytest.param(
            [{"type": "dangerous_tool_use", "classifier_context": {}, "classifier_tool_calls": []}],
            "`safeguards.0.classifier_tool_calls` is not available through this gateway, which "
            "forwards only a review's `type` and `classifier_context`.",
            id="another-key",
        ),
        pytest.param(
            {"type": "dangerous_tool_use"},
            "`safeguards` must be an array, not an object: this gateway checks every review "
            "before it forwards a request.",
            id="not-an-array",
        ),
        pytest.param(
            ["dangerous_tool_use"],
            "`safeguards.0` must be an object, not a string: this gateway checks every review "
            "before it forwards a request.",
            id="not-an-object",
        ),
    ],
)
async def test_any_other_review_is_refused(upstream, stream, safeguards, refusal):
    """Another kind of review, or more asked of this one, is work nobody has reviewed here."""
    with pytest.raises(ServerToolRefused) as refused:
        await call_native(
            stream, native_body(safeguards=safeguards), {"anthropic-beta": _REVIEW_BETAS}
        )

    assert refused.value.status == 400
    assert refused.value.message == refusal
    assert upstream == []


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(("name", "recorded"), sorted(claude_code_requests().items()))
async def test_a_claude_code_request_goes_through_unchanged(upstream, stream, name, recorded):
    """A whole request Claude Code sent -- a tool call's result, mid-conversation -- as recorded."""
    body = {**recorded["body"], "stream": stream}

    await call_native(stream, body, {"anthropic-beta": recorded["anthropic-beta"]})

    (sent,) = upstream
    assert sent["json"] == {**body, "model": "claude-x"}
    assert sent["headers"]["anthropic-beta"] == recorded["anthropic-beta"]


@pytest.mark.asyncio
@STREAMS
async def test_the_callers_own_values_are_never_read_as_markers(upstream, stream):
    """A tool's schema and examples, and a tool call's input, hold the caller's data.

    A ``cache_control`` key there marks nothing, and is forwarded as sent.
    """
    tool = {
        "name": "Store",
        "description": "Store a setting",
        "input_schema": {"type": "object", "properties": {"cache_control": {"ttl": "1h"}}},
        "input_examples": [{"cache_control": LONG_CACHE}],
    }
    calls = [
        {"type": "tool_use", "id": "tu_1", "name": "Store", "input": {"cache_control": LONG_CACHE}}
    ]
    messages = [
        {"role": "user", "content": "store it"},
        {"role": "assistant", "content": calls},
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "ok"}],
        },
    ]
    body = native_body(tools=[tool], messages=messages)

    await call_native(stream, body)

    (sent,) = upstream
    assert sent["json"]["tools"] == [tool]
    assert sent["json"]["messages"] == messages


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"speed": "standard"}, id="standard-speed"),
        pytest.param({"inference_geo": "global"}, id="global-inference"),
        pytest.param({"cache_control": {"type": "ephemeral", "ttl": "5m"}}, id="five-minutes"),
        pytest.param({"cache_control": {"type": "ephemeral", "ttl": None}}, id="default-ttl"),
        pytest.param({"context_management": {"edits": []}}, id="no-edits"),
        pytest.param(
            {
                "context_management": {
                    "edits": [
                        {
                            "type": "clear_tool_uses_20250919",
                            "trigger": {"type": "input_tokens", "value": 100000},
                        },
                        {"type": "clear_thinking_20251015", "keep": "all"},
                    ]
                }
            },
            id="clearing-edits",
        ),
        pytest.param({"service_tier": "standard_only"}, id="standard-tier"),
        pytest.param({"service_tier": "auto"}, id="default-tier"),
        # The scope Claude Code can give its markers decides who may read the entry,
        # which is still written and read at the cache rates.
        pytest.param(
            {"cache_control": {"type": "ephemeral", "ttl": "5m", "scope": "global"}},
            id="global-scope",
        ),
        pytest.param({"cache_control": {"type": "ephemeral", "scope": None}}, id="no-scope"),
        pytest.param({"context_management": {"edits": None}}, id="null-edits"),
        # A field set to null asks for nothing.
        pytest.param(
            {
                "fallbacks": None,
                "compaction": None,
                "speed": None,
                "inference_geo": None,
                "context_management": None,
                "cache_control": None,
                "safeguards": None,
            },
            id="nulls",
        ),
    ],
)
async def test_an_option_at_the_rate_billing_charges_goes_through(upstream, stream, extra):
    body = native_body(**extra)

    await call_native(stream, body)

    (sent,) = upstream
    for name, value in extra.items():
        assert sent["json"][name] == value


def test_a_marker_however_deeply_nested_is_found():
    """The request is walked without recursion, so no nesting is too deep to check."""
    from serving.adapters.anthropic import long_cache_lifetime

    block: dict[str, Any] = {"type": "text", "text": "x", "cache_control": LONG_CACHE}
    for _ in range(5000):
        block = {"type": "tool_result", "tool_use_id": "tu_1", "content": [block]}
    body = native_body(messages=[{"role": "user", "content": [block]}])

    path, ttl = long_cache_lifetime(body)

    assert ttl == "1h"
    # The path is named by its start and its end, cut in between.
    assert path.startswith("messages.0.content.0.content.0.content.0")
    assert path.endswith(".content.0.content.0.cache_control")
    assert "…" in path
    assert len(path) <= 160


#: A server tool, as a request in a malformed shape would carry it past the checks.
_SERVER_TOOL: dict[str, Any] = {"type": "web_search_20260318", "name": "web_search"}


def _adding(tool: dict[str, Any]) -> list[dict[str, Any]]:
    """A conversation whose last message adds *tool* (a ``tool_addition`` block)."""
    return [
        {"role": "user", "content": "hi"},
        {"role": "system", "content": [{"type": "tool_addition", "tool": tool}]},
    ]


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(
    ("extra", "named"),
    [
        pytest.param(
            {"context_management": [{"type": "compact_20260112"}]},
            "`context_management` must be an object, not an array",
            id="context-management-array",
        ),
        pytest.param(
            {"context_management": "compact_20260112"},
            "`context_management` must be an object, not a string",
            id="context-management-string",
        ),
        pytest.param(
            {"context_management": {"edits": {"type": "compact_20260112"}}},
            "`context_management.edits` must be an array, not an object",
            id="edits-object",
        ),
        pytest.param(
            {"context_management": {"edits": "compact_20260112"}},
            "`context_management.edits` must be an array, not a string",
            id="edits-string",
        ),
        pytest.param(
            {"context_management": {"edits": [["compact_20260112"]]}},
            "`context_management.edits.0` must be an object, not an array",
            id="edit-array",
        ),
        pytest.param(
            {"tools": _SERVER_TOOL},
            "`tools` must be an array, not an object",
            id="tools-object",
        ),
        pytest.param(
            {"tools": ["web_search_20260318"]},
            "`tools.0` must be an object, not a string",
            id="tool-string",
        ),
        pytest.param(
            {"messages": _adding({"type": "tool_definition", "definition": [_SERVER_TOOL]})},
            "`messages.1.content.0.tool.definition` must be an object, not an array",
            id="definition-array",
        ),
        pytest.param(
            {"messages": _adding({"type": "tool_definition"})},
            "`messages.1.content.0.tool.definition` must be an object, not null",
            id="definition-missing",
        ),
        pytest.param(
            {"cache_control": "ephemeral"},
            "`cache_control` must be an object, not a string",
            id="marker-string",
        ),
        pytest.param(
            {"system": [{"type": "text", "text": "s", "cache_control": ["ephemeral"]}]},
            "`system.0.cache_control` must be an object, not an array",
            id="marker-array",
        ),
        # A service tier is matched against the reviewed ones, never looked up as is.
        pytest.param(
            {"service_tier": {"tier": "priority"}},
            "`service_tier` {'tier': 'priority'} is not available",
            id="service-tier-object",
        ),
        pytest.param(
            {"service_tier": ["auto"]},
            "`service_tier` ['auto'] is not available",
            id="service-tier-array",
        ),
    ],
)
async def test_what_the_checks_read_in_another_json_type_is_refused(upstream, stream, extra, named):
    """A field the checks read, held in a type the API does not take, could hide anything.

    ``tools`` as one object, an edit list as an object, a tool added as a list: each
    was forwarded unchecked.
    """
    with pytest.raises(ServerToolRefused) as refused:
        await call_native(stream, native_body(**extra))

    assert refused.value.status == 400
    assert named in refused.value.message
    assert upstream == []


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(
    ("extra", "named"),
    [
        pytest.param(
            {"cache_control": {"type": "persistent"}},
            "`cache_control.type` 'persistent' is not available",
            id="another-type",
        ),
        pytest.param({"cache_control": {"ttl": "5m"}}, "`cache_control.type` None", id="no-type"),
        pytest.param(
            {"cache_control": {"type": "ephemeral", "priority": "high"}},
            "`cache_control.priority` is not available",
            id="unknown-key",
        ),
        pytest.param(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "hi",
                                "cache_control": {"type": "ephemeral", "ttl": "5m", "pin": True},
                            }
                        ],
                    }
                ]
            },
            "`messages.0.content.0.cache_control.pin` is not available",
            id="unknown-key-on-a-block",
        ),
        pytest.param(
            {
                "system": [
                    {
                        "type": "text",
                        "text": "s",
                        "cache_control": {"type": "ephemeral", "scope": "org"},
                    }
                ]
            },
            "`system.0.cache_control.scope` 'org' is not available",
            id="another-scope",
        ),
    ],
)
async def test_a_cache_marker_asking_for_anything_but_an_ephemeral_entry_is_refused(
    upstream, stream, extra, named
):
    """A marker holds its type, lifetime and scope; anything else is unreviewed."""
    with pytest.raises(ServerToolRefused) as refused:
        await call_native(stream, native_body(**extra))

    assert refused.value.status == 400
    assert named in refused.value.message
    assert upstream == []


#: Text a caller could put in a name or value to forge a log line or garble a
#: terminal: a line break, an escape sequence and a direction override.
_FORGED = "\n[ERROR] forged\x1b[2J\u202e"


@pytest.mark.asyncio
@STREAMS
@pytest.mark.parametrize(
    ("extra", "headers"),
    [
        pytest.param({_FORGED: True}, None, id="field"),
        pytest.param({"x" * 10_000: True}, None, id="long-field"),
        pytest.param({"context_management": {_FORGED: True}}, None, id="context-management-key"),
        pytest.param({"context_management": {"edits": [{"type": _FORGED}]}}, None, id="edit"),
        pytest.param({"cache_control": {"type": "ephemeral", _FORGED: 1}}, None, id="marker-key"),
        pytest.param({"cache_control": {"type": _FORGED}}, None, id="marker-type"),
        pytest.param(
            {"cache_control": {"type": "ephemeral", "ttl": _FORGED * 1000}}, None, id="ttl"
        ),
        pytest.param({"cache_control": {"type": "ephemeral", "scope": _FORGED}}, None, id="scope"),
        pytest.param({"speed": _FORGED}, None, id="speed"),
        pytest.param({"inference_geo": _FORGED * 1000}, None, id="inference-geo"),
        pytest.param({"service_tier": _FORGED}, None, id="service-tier"),
        pytest.param({"safeguards": [{"type": _FORGED}]}, None, id="review-kind"),
        pytest.param(
            {"safeguards": [{"type": "dangerous_tool_use", _FORGED: 1}]}, None, id="review-key"
        ),
        pytest.param({"tools": [{"type": _FORGED, "name": "t"}]}, None, id="tool-type"),
        pytest.param({"messages": _adding({"type": _FORGED})}, None, id="tool-addition"),
        # A marker under keys of the caller's own: the path names them.
        pytest.param(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "hi",
                                _FORGED: [{"k" * 500: {"cache_control": LONG_CACHE}}],
                            }
                        ],
                    }
                ]
            },
            None,
            id="path",
        ),
        pytest.param({}, {"anthropic-beta": f"claude-code-20250219,{_FORGED}"}, id="beta"),
        pytest.param({}, {"anthropic-beta": "mcp-client-" + _FORGED * 1000}, id="server-beta"),
    ],
)
async def test_a_refusal_shows_the_callers_text_escaped_and_cut(upstream, stream, extra, headers):
    """What a refusal names is the caller's text, answered, logged and stored with the request.

    It is shown escaped, as Python writes a string, and cut: a line break or escape
    sequence in a field name came back raw in the message and its warning log line.
    """
    with pytest.raises(ServerToolRefused) as refused:
        await call_native(stream, native_body(**extra), headers)

    message = refused.value.message
    assert message.isprintable(), message
    assert len(message) < 400
    assert upstream == []


@pytest.mark.asyncio
@STREAMS
async def test_a_refused_field_is_named_as_the_caller_can_find_it(upstream, stream):
    with pytest.raises(ServerToolRefused) as refused:
        await call_native(stream, native_body(**{_FORGED: True}))

    assert refused.value.message.startswith(f"{_FORGED!r} is not available through this gateway")
