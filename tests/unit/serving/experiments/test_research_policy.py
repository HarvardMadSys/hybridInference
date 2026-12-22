"""The research policy (``serving.experiments.research_policy``).

What every experiment the research platform proposes keeps, whoever saves it:
only consenting users' requests, no text, no capacity shared with users'
requests, the lowest priority, one named route as the target, and a daily cap.
"""

from __future__ import annotations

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
