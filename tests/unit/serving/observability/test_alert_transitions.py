"""Edge detection that gives the gateway's fire-only alerts a resolved state."""

from __future__ import annotations

import pytest

from serving.observability.alert_transitions import ThresholdTransitionTracker


def tracker(**kwargs: object) -> ThresholdTransitionTracker:
    defaults: dict[str, object] = {"clear_after_sec": 0.0, "stale_after_sec": None}
    defaults.update(kwargs)
    return ThresholdTransitionTracker(**defaults)  # type: ignore[arg-type]


def test_resolves_once_and_then_stays_quiet() -> None:
    t = tracker()
    t.observe("k", breached=True, now=0.0)
    assert t.observe("k", breached=False, now=1.0) == "resolved"
    assert not t.is_firing("k")
    # Healthy with no incident open is the overwhelmingly common evaluation and
    # must never produce a message.
    assert t.observe("k", breached=False, now=2.0) is None


def test_healthy_from_the_start_never_notifies() -> None:
    t = tracker()
    assert t.observe("k", breached=False, now=0.0) is None
    assert not t.is_firing("k")


class TestFlapping:
    """A metric sitting on its threshold must not emit a transition per sample."""

    def test_a_dip_within_the_settling_period_does_not_resolve(self) -> None:
        t = tracker(clear_after_sec=120.0)
        assert t.observe("k", breached=True, now=0.0) == "firing"
        # Dips healthy, then breaches again before the incident may close.
        assert t.observe("k", breached=False, now=30.0) is None
        assert t.observe("k", breached=True, now=60.0) is None
        assert t.is_firing("k")

    def test_the_settling_clock_restarts_after_a_dip(self) -> None:
        t = tracker(clear_after_sec=120.0)
        t.observe("k", breached=True, now=0.0)
        t.observe("k", breached=False, now=30.0)
        t.observe("k", breached=True, now=60.0)
        # The clock runs from the moment the metric goes clear, not from when it
        # broke ("stay clear for 120s" is the property on-call cares about), and
        # the breach at 60 discarded the earlier one — so it starts again here,
        # at 100.
        assert t.observe("k", breached=False, now=100.0) is None
        assert t.observe("k", breached=False, now=219.0) is None
        assert t.observe("k", breached=False, now=220.0) == "resolved"


class TestSilence:
    """Rules run on request records, so a breach then no traffic never re-evaluates."""

    def test_sweep_closes_an_incident_whose_rule_went_quiet(self) -> None:
        t = tracker(stale_after_sec=900.0)
        t.observe("k", breached=True, now=0.0)
        # Without this the incident stays open forever, holding principal quota
        # until it is exhausted and real outages start being suppressed.
        assert t.sweep(now=899.0) == []
        assert t.sweep(now=900.0) == ["k"]
        assert not t.is_firing("k")


def test_forget_drops_state_without_emitting() -> None:
    t = tracker()
    t.observe("k", breached=True, now=0.0)
    t.forget("k")
    assert not t.is_firing("k")
    # The next breach is a fresh incident, not a continuation.
    assert t.observe("k", breached=True, now=1.0) == "firing"


@pytest.mark.parametrize(
    "kwargs",
    [{"clear_after_sec": -1.0}, {"stale_after_sec": 0.0}, {"stale_after_sec": -1.0}],
)
def test_rejects_incoherent_configuration(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        tracker(**kwargs)


class TestStateAlerts:
    """An open circuit or a disconnected store is not a metric.

    It reports a condition the process already tracks, so there is exactly one
    healthy edge ever — a settling period would mean the incident never closes
    — and silence means nothing was observed, not that the condition cleared.
    """

    def state(self) -> ThresholdTransitionTracker:
        return ThresholdTransitionTracker(clear_after_sec=0.0, stale_after_sec=None)

    def test_silence_never_resolves_an_open_circuit(self) -> None:
        t = self.state()
        t.observe("circuit_open:zhipu", breached=True, now=0.0)
        # Sweeping this would announce the outage as over while it is ongoing.
        assert t.sweep(now=100_000.0) == []
        assert t.is_firing("circuit_open:zhipu")


class TestASettledStateEdge:
    """A flapping state alert settles its one healthy edge, confirmed by a timer."""

    key = "circuit_open:zhipu"

    def state(self) -> ThresholdTransitionTracker:
        return ThresholdTransitionTracker(clear_after_sec=0.0, stale_after_sec=None)

    def test_confirming_the_same_clear_closes_it(self) -> None:
        t = self.state()
        t.observe(self.key, breached=True, now=0.0)
        t.observe(self.key, breached=False, now=1.0, clear_after=60.0)
        assert t.confirm_clear(self.key, started_at=1.0) is True
        assert not t.is_firing(self.key)
        # Once closed, a late duplicate confirmation is a no-op.
        assert t.confirm_clear(self.key, started_at=1.0) is False

    def test_an_older_clear_cannot_confirm_a_newer_one(self) -> None:
        t = self.state()
        t.observe(self.key, breached=True, now=0.0)
        t.observe(self.key, breached=False, now=1.0, clear_after=60.0)
        t.observe(self.key, breached=True, now=2.0)
        t.observe(self.key, breached=False, now=3.0, clear_after=60.0)
        assert t.confirm_clear(self.key, started_at=1.0) is False
        assert t.confirm_clear(self.key, started_at=3.0) is True

    def test_confirming_never_starts_a_clear(self) -> None:
        t = self.state()
        t.observe(self.key, breached=True, now=0.0)
        assert t.confirm_clear(self.key, started_at=0.0) is False
        assert t.settling_since(self.key) is None
        assert t.is_firing(self.key)

    def test_restart_settling_cancels_a_pending_clear(self) -> None:
        t = self.state()
        t.observe(self.key, breached=True, now=0.0)
        t.observe(self.key, breached=False, now=1.0, clear_after=60.0)
        t.restart_settling(self.key)
        assert t.confirm_clear(self.key, started_at=1.0) is False

    def test_a_healthy_observation_past_the_period_closes_on_the_spot(self) -> None:
        t = self.state()
        t.observe(self.key, breached=True, now=0.0)
        t.observe(self.key, breached=False, now=1.0, clear_after=60.0)
        assert t.observe(self.key, breached=False, now=61.0, clear_after=60.0) == "resolved"


class TestUndeliveredResolutions:
    """observe/sweep clear the key before the caller knows if it was sent."""

    def test_rearm_restores_a_resolution_that_was_not_delivered(self) -> None:
        t = tracker()
        t.observe("k", breached=True, now=0.0)
        assert t.observe("k", breached=False, now=1.0) == "resolved"

        t.rearm("k", now=1.0)

        assert t.is_firing("k")
        # The next healthy observation retries rather than losing it outright.
        assert t.observe("k", breached=False, now=2.0) == "resolved"

    def test_retry_in_is_ignored_when_staleness_is_disabled(self) -> None:
        t = tracker(stale_after_sec=None)
        t.observe("k", breached=True, now=0.0)
        t.rearm("k", now=10.0, retry_in=60.0)
        assert t.sweep(now=100_000.0) == []

    def test_rearm_does_not_re_emit_a_firing_edge(self) -> None:
        # The incident was never closed, so re-announcing it would post a
        # duplicate outage message for an outage already reported.
        t = tracker()
        t.observe("k", breached=True, now=0.0)
        t.observe("k", breached=False, now=1.0)
        t.rearm("k", now=1.0)

        assert t.observe("k", breached=True, now=2.0) is None


class TestPerKeyStaleness:
    """One shared bound has to be the longest rule's, which is wrong for the rest."""

    def test_rearm_keeps_the_key_on_its_own_window(self) -> None:
        # observe/sweep delete the key before the caller knows whether the
        # resolution was sent, so the bound has to outlive the entry itself.
        t = tracker(stale_after_sec=7_200.0)
        t.observe("k", breached=True, now=0.0, stale_after=120.0)
        assert t.sweep(now=120.0) == ["k"]

        t.rearm("k", now=120.0)

        # Its own 120s window, not the tracker's 7200s default.
        assert t.sweep(now=239.0) == []
        assert t.sweep(now=240.0) == ["k"]

    def test_forget_drops_the_remembered_window_too(self) -> None:
        t = tracker(stale_after_sec=900.0)
        t.observe("k", breached=True, now=0.0, stale_after=120.0)
        t.forget("k")

        t.observe("k", breached=True, now=0.0)

        assert t.sweep(now=120.0) == []
        assert t.sweep(now=900.0) == ["k"]
