"""Which sampled requests an experiment's filters leave out, and why."""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest

from serving.config.experiments import ExperimentFilters
from serving.experiments.filters import (
    RequestFeatures,
    message_chars,
    prompt_chars,
    rejection,
    requested_stream,
)
from tests.fixtures.experiments import NOW


def _features(**changes) -> RequestFeatures:
    base = RequestFeatures(
        surface="chat",
        role="free",
        user_id="u-1",
        project_id="p-1",
        organization_id="o-1",
        research_consent_at=None,
        received_at=NOW,
        stream=True,
        source="interactive",
        prompt_chars=100,
    )
    return dataclasses.replace(base, **changes)


def test_the_default_filters_take_interactive_requests_on_every_surface():
    for surface in ("chat", "completions", "responses"):
        assert rejection(ExperimentFilters(), _features(surface=surface)) is None
    assert rejection(ExperimentFilters(), _features(source="batch")) == "source"
    assert rejection(ExperimentFilters(source="any"), _features(source="batch")) is None
    assert rejection(ExperimentFilters(source="batch"), _features()) == "source"


@pytest.mark.parametrize(
    ("filters", "features", "reason"),
    [
        (ExperimentFilters(surfaces=("responses",)), {"surface": "chat"}, "surface"),
        (ExperimentFilters(surfaces=("chat", "responses")), {"surface": "responses"}, None),
        (ExperimentFilters(include_roles=("pro",)), {"role": "free"}, "role"),
        (ExperimentFilters(include_roles=("pro",)), {"role": "pro"}, None),
        (ExperimentFilters(exclude_roles=("admin",)), {"role": "admin"}, "role"),
        (ExperimentFilters(exclude_users=("u-1",)), {}, "user"),
        (ExperimentFilters(exclude_users=("u-1",)), {"user_id": None}, None),
        (ExperimentFilters(exclude_projects=("p-1",)), {}, "project"),
        (ExperimentFilters(exclude_projects=("p-1",)), {"project_id": None}, None),
        (ExperimentFilters(exclude_organizations=("o-1",)), {}, "organization"),
        (ExperimentFilters(exclude_organizations=("o-1",)), {"organization_id": None}, None),
        (ExperimentFilters(stream="stream"), {"stream": False}, "stream"),
        (ExperimentFilters(stream="non_stream"), {"stream": True}, "stream"),
        (ExperimentFilters(stream="non_stream"), {"stream": False}, None),
        (ExperimentFilters(max_prompt_chars=99), {}, "prompt_chars"),
        (ExperimentFilters(max_prompt_chars=100), {}, None),
    ],
)
def test_each_filter_names_itself(filters, features, reason):
    assert rejection(filters, _features(**features)) == reason


def test_consent_must_come_at_or_before_the_request():
    only = ExperimentFilters(research_consent_only=True)
    assert rejection(only, _features()) == "research_consent"
    assert rejection(only, _features(research_consent_at=NOW + timedelta(seconds=1))) == (
        "research_consent"
    )
    assert rejection(only, _features(research_consent_at=NOW)) is None
    assert rejection(only, _features(research_consent_at=NOW - timedelta(days=3))) is None
    # Without the filter, consent does not matter.
    assert rejection(ExperimentFilters(), _features()) is None


def test_message_chars_counts_text_only():
    messages = [
        {"role": "system", "content": "abc"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "hello"},
                {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}},
            ],
        },
        {"role": "assistant", "content": None, "tool_calls": [{"function": {"arguments": "{}"}}]},
        "not a message",
    ]
    assert message_chars(messages) == 8
    assert message_chars([]) == 0


def test_prompt_chars_reads_each_surface_from_its_body():
    chat = {"messages": [{"role": "user", "content": "hello"}]}
    assert prompt_chars("chat", chat) == 5
    # /completion sends messages, /v1/completions a prompt.
    assert prompt_chars("completions", chat) == 5
    assert prompt_chars("completions", {"prompt": "four"}) == 4
    assert prompt_chars("completions", {}) == 0
    responses = {
        "instructions": "be brief",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "hi there"}]},
            {"type": "function_call_output", "call_id": "c1", "output": "ignored"},
        ],
    }
    assert prompt_chars("responses", responses) == 16
    assert prompt_chars("responses", {"input": "plain text"}) == 10
    # The history a previous_response_id names is not read before the request runs.
    assert prompt_chars("responses", {"previous_response_id": "resp_1", "input": "ok"}) == 2
    # Messages keep the system prompt beside the messages: a string or text blocks.
    messages = {
        "system": [{"type": "text", "text": "be brief"}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "input": {"q": "x"}}]},
        ],
    }
    assert prompt_chars("messages", messages) == 10
    assert prompt_chars("messages", {"system": "abc", "messages": "not a list"}) == 3
    assert prompt_chars("messages", {}) == 0


@pytest.mark.parametrize(
    ("value", "stream"),
    [
        (True, True),
        (False, False),
        (None, False),
        ("true", True),
        ("false", False),
        ("0", False),
        (1, True),
        # A value the request schema refuses asks for nothing: the request is refused.
        ("maybe", False),
        ({"a": 1}, False),
    ],
)
def test_the_stream_flag_is_read_as_the_request_schema_reads_it(value, stream):
    assert requested_stream(value) is stream
