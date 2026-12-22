"""Regression tests for serving.adapters.profiles."""

from __future__ import annotations

import copy

import pytest

from serving.adapters.profiles import (
    _DEFAULT_STREAM_IDLE_TIMEOUT_S,
    ProviderProfile,
    drop_reasoning_only_turns,
    get_stream_idle_timeout_seconds,
    normalize_messages_for_profile,
    normalize_tools_for_profile,
    normalize_usage_deepseek,
    normalize_usage_default,
)


def test_stream_idle_default_stays_under_the_proxy_read_timeout() -> None:
    """The gateway must reach its own verdict before the proxy tears the stream down."""
    assert _DEFAULT_STREAM_IDLE_TIMEOUT_S < 300.0


@pytest.mark.parametrize("raw", ["", "  ", "nope"])
def test_stream_idle_timeout_blank_or_invalid_env_keeps_the_default(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
) -> None:
    """A typo must not silently disable it -- silent-off is the bug being fixed."""
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", raw)
    assert get_stream_idle_timeout_seconds(ProviderProfile.OPENROUTER) == 180.0


# ---------------------------------------------------------------------------
# Usage normalization: normalize_usage_default
# ---------------------------------------------------------------------------


def test_normalize_usage_deepseek_miss_only_reported() -> None:
    """DeepSeek reporting only prompt_cache_miss_tokens is still a confirmed miss."""
    info = normalize_usage_deepseek(
        {
            "prompt_tokens": 50,
            "completion_tokens": 10,
            "total_tokens": 60,
            "prompt_cache_miss_tokens": 50,
        }
    )
    assert info.cache_read_tokens == 0
    assert info.cache_read_reported is True
    assert info.to_dict()["cache_read_tokens"] == 0


def test_normalize_usage_deepseek_rebuilds_missing_prompt_tokens_from_hit_and_miss() -> None:
    info = normalize_usage_deepseek(
        {"completion_tokens": 10, "prompt_cache_hit_tokens": 30, "prompt_cache_miss_tokens": 20}
    )
    assert info.prompt_tokens == 50
    assert info.cache_read_tokens == 30


# ---------------------------------------------------------------------------
# Tool schema normalization: normalize_tools_for_profile
# ---------------------------------------------------------------------------


def test_normalize_tools_empty_or_none_passthrough() -> None:
    """No tools on the request -> nothing to normalize."""
    assert normalize_tools_for_profile(ProviderProfile.KIMI, None) is None
    assert normalize_tools_for_profile(ProviderProfile.KIMI, []) == []


def test_normalize_tools_kimi_pushes_parent_type_into_typeless_branches() -> None:
    """Dropping the parent "type" must not loosen validation.

    When an anyOf branch relies on the parent for its only type constraint
    (object-only keywords like "required" don't reject non-objects), the
    parent "type" is pushed down into that branch rather than simply deleted,
    so the object constraint is preserved while still satisfying Moonshot's
    "type in the anyOf items, not beside them" rule.
    """
    tools = [
        {
            "type": "function",
            "function": {
                "name": "f",
                "parameters": {
                    "type": "object",
                    "anyOf": [
                        {"required": ["a"]},  # no own "type" -> must inherit object
                        {"type": "string"},  # own "type" -> left as-is
                    ],
                },
            },
        }
    ]
    params = normalize_tools_for_profile(ProviderProfile.KIMI, tools)[0]["function"]["parameters"]
    assert "type" not in params
    assert params["anyOf"][0] == {"type": "object", "required": ["a"]}
    assert params["anyOf"][1] == {"type": "string"}


def test_normalize_tools_kimi_tool_without_parameters_passthrough() -> None:
    """A tool with no "parameters" key at all has nothing to sanitize."""
    tools = [{"type": "function", "function": {"name": "no_args_tool"}}]
    result = normalize_tools_for_profile(ProviderProfile.KIMI, tools)
    assert result[0] == tools[0]


def test_normalize_tools_minimax_defaults_missing_parameters() -> None:
    """MiniMax rejects a tool def with no "parameters" key at all:

    '{"type":"error","error":{"type":"bad_request_error","message":"invalid
    params, function name or parameters is empty (2013)"...}}' (prod
    req_534feefacd484f0891c240344f12e02c, tool {"name": "web_search",
    "description": ""} with no "parameters" key).
    """
    tools = [{"type": "function", "function": {"name": "web_search", "description": ""}}]
    result = normalize_tools_for_profile(ProviderProfile.MINIMAX, tools)
    assert result[0]["function"]["parameters"] == {"type": "object", "properties": {}}
    assert result[0]["function"]["name"] == "web_search"
    # Original input is not mutated.
    assert "parameters" not in tools[0]["function"]


def test_normalize_tools_minimax_leaves_populated_parameters_untouched() -> None:
    """A tool that already declares a real parameters schema passes through as-is."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "f",
                "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
            },
        }
    ]
    result = normalize_tools_for_profile(ProviderProfile.MINIMAX, tools)
    assert result[0]["function"]["parameters"]["properties"]["x"]["type"] == "string"


# ---------------------------------------------------------------------------
# Message normalization: normalize_messages_for_profile (MiniMax 2013 guard)
# ---------------------------------------------------------------------------
#
# MiniMax rejects any history where an assistant tool_calls message is not
# immediately followed by tool messages answering all of its ids:
# '{"type":"error","error":{"type":"bad_request_error","message":"invalid
# params, tool call result does not follow tool call (2013)"}}'. Agent clients
# routinely produce such histories and every other provider accepts them.


def _tool_call(call_id: str, name: str = "f") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
    }


def test_normalize_messages_orphan_tool_calls_with_text_keeps_text() -> None:
    """Unanswered tool_calls beside real text: strip the calls, keep the turn."""
    messages = [
        {"role": "assistant", "content": "let me check", "tool_calls": [_tool_call("a")]},
        {"role": "user", "content": "never mind"},
    ]
    result = normalize_messages_for_profile(ProviderProfile.MINIMAX, messages)
    assert result == [
        {"role": "assistant", "content": "let me check"},
        {"role": "user", "content": "never mind"},
    ]


@pytest.mark.parametrize("content", [None, ""])
def test_normalize_messages_orphan_tool_calls_without_content_drops_message(content) -> None:
    """A tool_calls-only assistant turn with no answers has nothing left to send."""
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": content, "tool_calls": [_tool_call("a")]},
        {"role": "assistant", "content": "answering directly"},
    ]
    result = normalize_messages_for_profile(ProviderProfile.MINIMAX, messages)
    assert result == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "answering directly"},
    ]


@pytest.mark.parametrize("content", [None, ""])
def test_normalize_messages_orphan_tool_calls_keep_a_turn_with_reasoning(content) -> None:
    """Thinking from an earlier turn (#2137) stays when its unanswered calls go."""
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": content,
            "reasoning_content": "I should look first.",
            "tool_calls": [_tool_call("a")],
        },
        {"role": "user", "content": "never mind"},
    ]
    result = normalize_messages_for_profile(ProviderProfile.MINIMAX, messages)
    assert result == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "reasoning_content": "I should look first."},
        {"role": "user", "content": "never mind"},
    ]


def test_normalize_messages_orphan_tool_after_user_becomes_user() -> None:
    """A tool result whose governing message is a user turn is downgraded."""
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "tool", "tool_call_id": "a", "name": "f", "content": "stale result"},
    ]
    result = normalize_messages_for_profile(ProviderProfile.MINIMAX, messages)
    assert result == [
        {"role": "user", "content": "hi"},
        {"role": "user", "content": "stale result"},
    ]


def test_normalize_messages_orphan_tool_with_mismatched_id_becomes_user() -> None:
    """A tool result the preceding assistant never called is downgraded."""
    messages = [
        {"role": "assistant", "content": None, "tool_calls": [_tool_call("a")]},
        {"role": "tool", "tool_call_id": "a", "content": "ra"},
        {"role": "tool", "tool_call_id": "zzz", "content": "stray"},
    ]
    result = normalize_messages_for_profile(ProviderProfile.MINIMAX, messages)
    assert result == [
        {"role": "assistant", "content": None, "tool_calls": [_tool_call("a")]},
        {"role": "tool", "tool_call_id": "a", "content": "ra"},
        {"role": "user", "content": "stray"},
    ]


def test_normalize_messages_real_world_deferred_results_shape() -> None:
    """Staging shape: calls answered many turns later, past an assistant text turn.

    The tool_calls-only assistant turn is dropped (its answers are not
    adjacent), and the late tool results are downgraded to user messages
    because their governing assistant has no matching tool_calls.
    """
    messages = [
        {"role": "system", "content": "sys"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [_tool_call("a"), _tool_call("b"), _tool_call("c")],
        },
        {"role": "user", "content": "interruption"},
        {"role": "assistant", "content": "some text"},
        {"role": "tool", "tool_call_id": "a", "content": "ra"},
        {"role": "tool", "tool_call_id": "b", "content": "rb"},
        {"role": "tool", "tool_call_id": "c", "content": "rc"},
        {"role": "user", "content": "continue"},
    ]
    result = normalize_messages_for_profile(ProviderProfile.MINIMAX, messages)
    assert result == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "interruption"},
        {"role": "assistant", "content": "some text"},
        {"role": "user", "content": "ra"},
        {"role": "user", "content": "rb"},
        {"role": "user", "content": "rc"},
        {"role": "user", "content": "continue"},
    ]


def test_normalize_messages_does_not_mutate_input() -> None:
    """Sanitizing is copy-on-write: the caller's list and dicts stay intact."""
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("a"), _tool_call("b")]},
        {"role": "tool", "tool_call_id": "a", "content": "ra"},
        {"role": "tool", "tool_call_id": "zzz", "content": "stray"},
        {"role": "assistant", "content": None, "tool_calls": [_tool_call("x")]},
    ]
    snapshot = copy.deepcopy(messages)
    normalize_messages_for_profile(ProviderProfile.MINIMAX, messages)
    assert messages == snapshot


# ---------------------------------------------------------------------------
# null *_tokens_details: unknown by default, a reported miss only when licensed
# ---------------------------------------------------------------------------

# Verbatim sglang usage for a cold prompt (h200a :8003, 2026-08-28).
_SGLANG_COLD = {
    "prompt_tokens": 4817,
    "total_tokens": 4818,
    "completion_tokens": 1,
    "prompt_tokens_details": None,
    "reasoning_tokens": 0,
}


def test_licensing_does_not_change_a_reported_hit() -> None:
    warm = {**_SGLANG_COLD, "prompt_tokens_details": {"cached_tokens": 4608}}

    for licensed in (False, True):
        info = normalize_usage_default(dict(warm), null_cache_details_means_miss=licensed)
        assert info.cache_read_tokens == 4608
        assert info.cache_read_reported is True


def test_licensing_does_not_invent_a_zero_without_a_details_key() -> None:
    usage = {"prompt_tokens": 415, "completion_tokens": 64, "total_tokens": 479}

    info = normalize_usage_default(usage, null_cache_details_means_miss=True)

    assert info.cache_read_reported is False


# ---------------------------------------------------------------------------
# Reasoning-only assistant turns: Cohere's own models (#2137)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "upstream_model",
    [
        "CohereLabs/c4ai-command-a-03-2025",
        "CohereLabs/c4ai-command-a-03-2025:cohere",
        "cohere/command-a",
        "c4ai-aya-expanse-32b",
        "command-r-plus",
        "command-r7b-12-2024",
        "command-a",
    ],
)
def test_reasoning_only_turn_is_dropped_for_a_cohere_model(upstream_model: str) -> None:
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "reasoning_content": "Let me think."},
        {"role": "user", "content": "Go on."},
    ]
    original = copy.deepcopy(messages)

    assert drop_reasoning_only_turns(upstream_model, messages) == [messages[0], messages[2]]
    assert messages == original


@pytest.mark.parametrize(
    "upstream_model",
    [
        "deepseek-ai/DeepSeek-V4-Flash:cohere",
        "Qwen/Qwen3-0.6B",
        "my-command-model",
        "acme/command-line-coder",
        "coherent-labs/foo-7b",
    ],
)
def test_reasoning_only_turn_is_kept_for_other_models(upstream_model: str) -> None:
    """Also for another vendor's model that Cohere serves, which takes the turn."""
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "reasoning_content": "Let me think."},
        {"role": "user", "content": "Go on."},
    ]
    assert drop_reasoning_only_turns(upstream_model, messages) == messages


def test_cohere_model_keeps_turns_with_an_answer_or_a_tool_call() -> None:
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "Hello.", "reasoning_content": "Greet."},
        {"role": "user", "content": "read it"},
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "Read first.",
            "tool_calls": [_tool_call("a")],
        },
        {"role": "tool", "tool_call_id": "a", "content": "text"},
    ]
    assert drop_reasoning_only_turns("cohere/command-a", messages) == messages
