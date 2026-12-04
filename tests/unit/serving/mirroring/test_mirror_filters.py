"""Which sampled requests a test's filters leave out, and why."""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest

from serving.config.traffic_mirrors import MirrorFilters
from serving.mirroring.filters import RequestFeatures, prompt_chars, rejection
from tests.fixtures.traffic_mirror import NOW


def _features(**changes) -> RequestFeatures:
    base = RequestFeatures(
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


def test_the_default_filters_take_interactive_requests_only():
    assert rejection(MirrorFilters(), _features()) is None
    assert rejection(MirrorFilters(), _features(source="batch")) == "source"
    assert rejection(MirrorFilters(source="any"), _features(source="batch")) is None
    assert rejection(MirrorFilters(source="batch"), _features()) == "source"


@pytest.mark.parametrize(
    ("filters", "features", "reason"),
    [
        (MirrorFilters(include_roles=("pro",)), {"role": "free"}, "role"),
        (MirrorFilters(include_roles=("pro",)), {"role": "pro"}, None),
        (MirrorFilters(exclude_roles=("admin",)), {"role": "admin"}, "role"),
        (MirrorFilters(exclude_users=("u-1",)), {}, "user"),
        (MirrorFilters(exclude_users=("u-1",)), {"user_id": None}, None),
        (MirrorFilters(exclude_projects=("p-1",)), {}, "project"),
        (MirrorFilters(exclude_projects=("p-1",)), {"project_id": None}, None),
        (MirrorFilters(exclude_organizations=("o-1",)), {}, "organization"),
        (MirrorFilters(exclude_organizations=("o-1",)), {"organization_id": None}, None),
        (MirrorFilters(stream="stream"), {"stream": False}, "stream"),
        (MirrorFilters(stream="non_stream"), {"stream": True}, "stream"),
        (MirrorFilters(stream="non_stream"), {"stream": False}, None),
        (MirrorFilters(max_prompt_chars=99), {}, "prompt_chars"),
        (MirrorFilters(max_prompt_chars=100), {}, None),
    ],
)
def test_each_filter_names_itself(filters, features, reason):
    assert rejection(filters, _features(**features)) == reason


def test_consent_must_come_at_or_before_the_request():
    only = MirrorFilters(research_consent_only=True)
    assert rejection(only, _features()) == "research_consent"
    assert rejection(only, _features(research_consent_at=NOW + timedelta(seconds=1))) == (
        "research_consent"
    )
    assert rejection(only, _features(research_consent_at=NOW)) is None
    assert rejection(only, _features(research_consent_at=NOW - timedelta(days=3))) is None
    # Without the filter, consent does not matter.
    assert rejection(MirrorFilters(), _features()) is None


def test_prompt_chars_counts_text_only():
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
    assert prompt_chars(messages) == 8
    assert prompt_chars([]) == 0
