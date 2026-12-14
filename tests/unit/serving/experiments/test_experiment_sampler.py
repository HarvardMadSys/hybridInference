"""Sampling by a keyed hash of the unit, and the weighted pick of a route."""

from __future__ import annotations

import pytest

from serving.experiments.sampler import is_sampled, unit_key, weighted_pick


@pytest.mark.parametrize(
    ("sample_by", "caller", "affinity", "session", "expected"),
    [
        ("conversation", "u-1", "aff", "s-1", "conversation:u-1:aff:s-1"),
        ("conversation", "u-1", None, "s-1", "conversation:u-1::s-1"),
        ("conversation", "u-1", "aff", None, "conversation:u-1:aff:"),
        # Nothing names the conversation: the caller does.
        ("conversation", "u-1", None, None, "caller:u-1"),
        # Nothing names the caller either: the request alone.
        ("conversation", None, None, None, "request:req_1"),
        ("caller", "u-1", "aff", "s-1", "caller:u-1"),
        ("caller", None, "aff", "s-1", "request:req_1"),
        ("request", "u-1", "aff", "s-1", "request:req_1"),
    ],
)
def test_the_unit_falls_back_from_conversation_to_caller_to_request(
    sample_by, caller, affinity, session, expected
):
    assert (
        unit_key(
            sample_by,
            request_id="req_1",
            caller=caller,
            affinity_key=affinity,
            session_id=session,
        )
        == expected
    )


def test_lowering_the_rate_keeps_a_subset_of_the_sampled_units():
    units = [f"request:req_{n}" for n in range(2000)]
    at_half = {unit for unit in units if is_sampled(0.5, "salt-1", unit)}
    at_tenth = {unit for unit in units if is_sampled(0.1, "salt-1", unit)}
    assert at_tenth <= at_half
    # Roughly the rate, as a hash should give.
    assert 800 < len(at_half) < 1200
    assert 120 < len(at_tenth) < 280


def test_the_pick_never_takes_a_choice_without_weight():
    choices = [("off", 0.0), ("on", 1.0), ("negative", -2.0)]
    assert {weighted_pick("salt-1", f"request:req_{n}", choices) for n in range(200)} == {"on"}
    assert weighted_pick("salt-1", "request:req_1", [("off", 0.0)]) is None
    assert weighted_pick("salt-1", "request:req_1", []) is None
