"""Tests for the shared prompt/system extractors in ``serving.utils.prompt_sampling``.

The storage layer stores each request's conversation turns once, in the dedicated
``api_logs.prompt`` column, and strips ``messages`` out of ``request_payload``
before insert. Rows written before that change still carry the copy inside the
payload. Every consumer of these helpers therefore has to read *both* shapes, so
these tests pin the fallback in both directions: an old-shape row (messages only
in the payload) and a new-shape row (messages only in the prompt column).
"""

from __future__ import annotations

import json

from serving.utils.prompt_sampling import (
    messages_of,
    system_opener,
    user_messages,
)

# --- row fixtures -----------------------------------------------------------

_TURNS = [
    {"role": "system", "content": "You are Claude Code, an agentic CLI."},
    {"role": "user", "content": "Fix the flaky test in test_router.py"},
    {"role": "assistant", "content": "Looking at it now."},
    {"role": "user", "content": "Also update the changelog"},
]

# Pre-dedup row: request_payload carries the whole body, prompt column unused here.
OLD_SHAPE_PAYLOAD = {"model": "glm-5.1", "stream": True, "messages": _TURNS}


class TestMessagesOf:
    def test_empty_prompt_column_falls_back_rather_than_returning_nothing(self):
        assert messages_of(OLD_SHAPE_PAYLOAD, "") == _TURNS


class TestSystemOpener:
    def test_anthropic_system_field_needs_no_fallback(self):
        """``system`` is a top-level payload field and is never stripped."""
        payload = {"system": "Kilo Code agent", "max_tokens": 4096}
        assert system_opener(payload, 200) == "Kilo Code agent"
        assert system_opener(payload, 200, "[]") == "Kilo Code agent"

    def test_openai_system_block_with_non_string_text(self):
        """Same coercion on the ``role: system`` message branch."""
        prompt = json.dumps(
            [
                {
                    "role": "system",
                    "content": [
                        {"type": "text", "text": 3.5},
                        {"type": "text", "text": "opencode here"},
                    ],
                }
            ]
        )
        assert system_opener({}, 200, prompt) == "3.5\nopencode here"


class TestUserMessages:
    def test_content_block_with_non_string_text(self):
        """A non-string ``text`` is rendered, not raised over.

        Live rows carry blocks like ``{"type": "text", "text": 123}``; before the
        value was coerced the join raised ``TypeError: sequence item 0: expected
        str instance, int found``, which 500s the admin Usage Insights endpoint
        that shares this helper.
        """
        prompt = json.dumps(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": 123},
                        {"type": "text", "text": "after the number"},
                    ],
                }
            ]
        )
        assert user_messages({}, 200, prompt) == ["123\nafter the number"]

    def test_null_block_text_drops_out_and_structured_text_becomes_json(self):
        prompt = json.dumps(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": None},
                        {"type": "text", "text": {"nested": 1}},
                        {"type": "text", "text": [1, 2]},
                        {"type": "text", "text": True},
                    ],
                }
            ]
        )
        assert user_messages({}, 200, prompt) == ['{"nested": 1}\n[1, 2]\ntrue']
