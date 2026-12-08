"""The research policy (``serving.experiments.research_policy``).

What every experiment the research platform proposes keeps, whoever saves it:
only consenting users' requests, no text, no capacity shared with users'
requests, the lowest priority, one named route as the target, and a daily cap.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta

import pytest

from serving.config.experiments import (
    MAX_EXPERIMENTS,
    EngineTarget,
    EngineVariant,
    Experiment,
    ExperimentCaps,
    ExperimentFilters,
    PromptEdit,
    PromptVariant,
)
from serving.experiments.research_policy import (
    MAX_RESEARCH_EXPERIMENTS,
    RESEARCH_ID_PREFIX,
    is_research_id,
    research_problems,
)

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _research(**changes) -> Experiment:
    """A research experiment that keeps the policy."""
    fields = {
        "experiment_id": "oe-latency-study",
        "name": "Latency study",
        "source_model": "chat-a",
        "variant": EngineVariant(EngineTarget(mode="route", model="research-lab", route_id="lab")),
        "rate": 0.01,
        "salt": "salt-1",
        "expires_at": NOW + timedelta(days=7),
        "filters": ExperimentFilters(research_consent_only=True),
        "caps": ExperimentCaps(max_in_flight=2, daily_requests=500),
    }
    fields.update(changes)
    return Experiment(**fields)


def test_a_compliant_experiment_has_no_problems():
    assert research_problems(_research()) == []


def test_the_prefix_names_research_experiments_only():
    assert RESEARCH_ID_PREFIX == "oe-"
    assert is_research_id("oe-latency-study")
    assert not is_research_id("latency-study")
    assert not is_research_id("toe-latency")


def test_research_cannot_take_up_every_experiment():
    assert MAX_RESEARCH_EXPERIMENTS < MAX_EXPERIMENTS


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"filters": ExperimentFilters(research_consent_only=False)}, "research_consent_only"),
        ({"store_text": True}, "store_text"),
        ({"allow_shared_capacity": True}, "allow_shared_capacity"),
        ({"priority": "faithful"}, "priority"),
        (
            {"variant": EngineVariant(EngineTarget(mode="route", model="research-lab"))},
            "variant.target.mode",
        ),
        (
            {
                "variant": EngineVariant(EngineTarget(mode="router", model="research-lab")),
                "filters": ExperimentFilters(
                    research_consent_only=True, surfaces=("chat", "completions", "responses")
                ),
            },
            "variant.target.mode",
        ),
        ({"caps": ExperimentCaps(max_in_flight=2, daily_requests=None)}, "caps.daily_requests"),
        (
            {
                "variant": PromptVariant(
                    EngineTarget(mode="route", model="chat-a"),
                    user=PromptEdit(at="end", text="Be concise."),
                )
            },
            "variant.target.mode",
        ),
    ],
)
def test_each_rule_names_the_field_to_change(changes, field):
    problems = research_problems(_research(**changes))

    assert len(problems) == 1
    assert field in problems[0]


def test_a_prompt_experiment_keeps_the_same_policy():
    """The text a researcher adds to the shadows' prompts is theirs; no rule reads it."""
    variant = PromptVariant(
        EngineTarget(mode="route", model="research-lab", route_id="lab"),
        system=PromptEdit(at="start", text="Answer in one paragraph."),
        user=PromptEdit(at="end", text="Be concise."),
    )

    assert research_problems(_research(variant=variant)) == []
    assert len(research_problems(_research(variant=variant, store_text=True))) == 1


def test_every_broken_rule_is_reported():
    experiment = dataclasses.replace(
        _research(),
        filters=ExperimentFilters(),
        store_text=True,
        allow_shared_capacity=True,
        priority="faithful",
        caps=ExperimentCaps(),
    )

    assert len(research_problems(experiment)) == 5


def test_an_administrators_narrowing_keeps_the_policy():
    """The filters only an administrator sets do not break it."""
    experiment = _research(
        filters=ExperimentFilters(
            research_consent_only=True,
            include_roles=("free",),
            exclude_users=("u-1",),
            exclude_organizations=("org-1",),
        ),
        state="running",
    )

    assert research_problems(experiment) == []
