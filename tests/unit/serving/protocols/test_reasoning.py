"""Reasoning intent is independent of routing, defaults, and history."""

from copy import deepcopy
from dataclasses import FrozenInstanceError

import pytest

from serving.protocols.reasoning import InvalidReasoning, ReasoningIntent, parse_reasoning


@pytest.mark.parametrize("surface", ["chat", "messages", "responses"])
def test_history_and_display_settings_do_not_turn_on_reasoning(surface):
    body = {
        "messages": [{"role": "assistant", "thinking": {"type": "enabled"}}],
        "reasoning": {"summary": "auto", "effort": None},
        "output_config": {"format": {"type": "json"}},
        "reasoning_effort": None,
        "max_tokens": 16,
    }
    assert parse_reasoning(body, surface) == ReasoningIntent()


@pytest.mark.parametrize(
    ("surface", "body", "fields"),
    [
        ("chat", {"chat_template_kwargs": {"thinking": False}}, ("chat_template_kwargs.thinking",)),
        (
            "chat",
            {"chat_template_kwargs": {"enable_thinking": False, "thinking": False}},
            ("chat_template_kwargs.thinking", "chat_template_kwargs.enable_thinking"),
        ),
        ("messages", {"reasoning_effort": "none"}, ("reasoning_effort",)),
        (
            "chat",
            {"thinking": {"type": "disabled"}, "reasoning_effort": "none"},
            ("thinking.type", "reasoning_effort"),
        ),
        ("responses", {"reasoning": {"effort": "none"}}, ("reasoning.effort",)),
        (
            "messages",
            {"thinking": {"type": "disabled"}, "output_config": {"effort": "high"}},
            ("thinking.type", "output_config.effort"),
        ),
    ],
)
def test_off_aliases_are_idempotent(surface, body, fields):
    original = deepcopy(body)
    intent = parse_reasoning(body, surface)
    assert intent == ReasoningIntent("off", source_fields=fields)
    assert intent.is_explicit
    assert body == original
    with pytest.raises(FrozenInstanceError):
        intent.effort = "high"


@pytest.mark.parametrize("kind", ["enabled", "adaptive"])
def test_keep_native_budget_and_explicit_level(kind):
    body = {"thinking": {"type": kind, "budget_tokens": 1024}, "output_config": {"effort": "high"}}
    intent = parse_reasoning(body, "messages")
    assert intent.mode == ("adaptive" if kind == "adaptive" else "effort")
    assert intent.is_explicit and intent.effort == "high" and intent.budget_tokens == 1024


@pytest.mark.parametrize(
    ("surface", "body", "fields"),
    [
        (
            "messages",
            {"output_config": {"effort": "low"}, "reasoning_effort": "high"},
            ("output_config.effort", "reasoning_effort"),
        ),
        (
            "chat",
            {"thinking": {"type": "disabled", "budget_tokens": 1024}},
            ("thinking.type", "thinking.budget_tokens"),
        ),
        (
            "messages",
            {"thinking": {"type": "adaptive"}, "reasoning_effort": "none"},
            ("thinking.type", "reasoning_effort"),
        ),
        (
            "messages",
            {
                "thinking": {"type": "disabled", "budget_tokens": 1024},
                "output_config": {"effort": "high"},
            },
            ("thinking.type", "thinking.budget_tokens", "output_config.effort"),
        ),
        (
            "messages",
            {
                "thinking": {"type": "disabled"},
                "output_config": {"effort": "high"},
                "reasoning_effort": "high",
            },
            ("thinking.type", "output_config.effort", "reasoning_effort"),
        ),
        (
            "chat",
            {"chat_template_kwargs": {"enable_thinking": True, "thinking": False}},
            ("chat_template_kwargs.thinking", "chat_template_kwargs.enable_thinking"),
        ),
        (
            "chat",
            {"chat_template_kwargs": {"enable_thinking": False}, "reasoning_effort": "high"},
            ("chat_template_kwargs.enable_thinking", "reasoning_effort"),
        ),
        (
            "chat",
            {"chat_template_kwargs": {"thinking": False}, "reasoning_effort": "high"},
            ("chat_template_kwargs.thinking", "reasoning_effort"),
        ),
        (
            "chat",
            {"chat_template_kwargs": {"thinking": True}, "thinking": {"type": "disabled"}},
            ("chat_template_kwargs.thinking", "thinking.type"),
        ),
    ],
)
def test_report_conflicting_fields_without_echoing_values(surface, body, fields):
    with pytest.raises(InvalidReasoning) as error:
        parse_reasoning(body, surface)
    assert all(field in str(error.value) for field in fields)
    assert "high" not in str(error.value) and "1024" not in str(error.value)


def test_messages_compatible_aliases_keep_one_level():
    body = {"output_config": {"effort": "low"}, "reasoning_effort": "low"}
    assert parse_reasoning(body, "messages") == ReasoningIntent(
        "effort", "low", source_fields=("reasoning_effort", "output_config.effort")
    )
