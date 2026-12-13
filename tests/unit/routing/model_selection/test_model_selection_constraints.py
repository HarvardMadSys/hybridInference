"""Which of a tier's candidates can serve a request (``routing.model_selection.constraints``)."""

from __future__ import annotations

import pytest

from routing.model_selection import (
    Candidate,
    CandidateInfo,
    DropReason,
    RequestFeatures,
    TurnKind,
    drop_reason,
)

WINDOW = 10_000
INFO = CandidateInfo(
    context_length=WINDOW,
    max_output_length=2_000,
    input_modalities=frozenset({"text", "image"}),
    supports_tools=True,
    reasoning_efforts=frozenset({"low", "high"}),
)


def _features(**overrides) -> RequestFeatures:
    return RequestFeatures(**{"prompt_tokens": 100, "turn": TurnKind.NEW_TURN, **overrides})


@pytest.mark.parametrize(
    ("candidate", "info", "features", "reason"),
    [
        pytest.param(
            Candidate("m"), None, _features(), DropReason.UNAVAILABLE, id="not-in-catalog"
        ),
        pytest.param(Candidate("m", "max"), INFO, _features(), DropReason.EFFORT, id="effort"),
        pytest.param(
            Candidate("m", "low"),
            CandidateInfo(WINDOW, 2_000),
            _features(),
            DropReason.EFFORT,
            id="effort-on-a-model-without-the-knob",
        ),
        pytest.param(
            Candidate("m"),
            CandidateInfo(WINDOW, 2_000, supports_tools=False),
            _features(uses_tools=True),
            DropReason.TOOLS,
            id="tools",
        ),
        pytest.param(
            Candidate("m"),
            INFO,
            _features(input_modalities=frozenset({"text", "audio"})),
            DropReason.MODALITY,
            id="modality",
        ),
        pytest.param(
            Candidate("m"), INFO, _features(prompt_tokens=WINDOW), DropReason.CONTEXT, id="context"
        ),
    ],
)
def test_each_reason_is_reported(candidate, info, features, reason):
    assert drop_reason(candidate, info, features) is reason
