"""Pairing the arms of a sample into one row, whichever comes first."""

from __future__ import annotations

from serving.experiments.pairs import PairRegistry
from serving.storage.experiment_store import ArmOutcome, ExperimentResult, ShadowOutcome


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _sample(shadow_request_id: str = "shd_1", **fields) -> ExperimentResult:
    base = {
        "experiment_id": "e1",
        "experiment_version": 1,
        "variant_kind": "engine",
        "shadow_request_id": shadow_request_id,
        "source_model": "chat-a",
        "surface": "chat",
        "target_mode": "route",
        "target_model": "chat-a",
    }
    return ExperimentResult(**{**base, **fields})


PRIMARY = ArmOutcome(status_code=200, latency_ms=10)
SHADOW = ShadowOutcome(status="ok", latency_ms=20)


def _registry(**kwargs):
    rows: list[ExperimentResult] = []
    clock = _Clock()
    return PairRegistry(rows.append, clock=clock, **kwargs), rows, clock


def test_the_user_first_then_the_shadow_makes_one_row():
    registry, rows, _ = _registry()
    assert registry.open("shd_1", _sample(), wait_s=60)
    assert registry.add_primary("shd_1", PRIMARY, primary_request_id="req_1")
    assert rows == []
    registry.add_shadow("shd_1", SHADOW, sample=_sample())
    assert len(rows) == 1
    assert (rows[0].primary, rows[0].shadow) == (PRIMARY, SHADOW)
    # The row names the user's request its arm was read from.
    assert rows[0].primary_request_id == "req_1"
    assert len(registry) == 0


def test_the_shadow_first_is_written_at_once_and_completed_by_the_user():
    registry, rows, _ = _registry()
    registry.open("shd_1", _sample(prompt_text="the prompt", store_text=True), wait_s=60)
    registry.add_shadow("shd_1", SHADOW, sample=_sample())
    assert len(rows) == 1
    assert (rows[0].primary, rows[0].shadow, rows[0].primary_request_id) == (None, SHADOW, None)
    assert rows[0].prompt_text == "the prompt"
    assert registry.add_primary("shd_1", PRIMARY, primary_request_id="req_1")
    assert len(rows) == 2
    # The completing write carries the user's arm and nothing written already.
    assert (rows[1].primary, rows[1].shadow, rows[1].prompt_text) == (PRIMARY, None, None)
    assert rows[1].primary_request_id == "req_1"
    assert len(registry) == 0


def test_a_declined_sample_waits_only_for_the_user():
    registry, rows, _ = _registry()
    assert registry.open_declined("shd_1", _sample(decline_reason="experiment_cap"), wait_s=60)
    assert registry.add_primary("shd_1", PRIMARY, primary_request_id="req_1")
    assert len(rows) == 1
    assert rows[0].decline_reason == "experiment_cap"
    assert rows[0].primary == PRIMARY


def test_an_open_sample_can_be_read_back():
    registry, _, _ = _registry()
    assert registry.sample("shd_1") is None
    registry.open("shd_1", _sample(store_text=True), wait_s=60)
    assert registry.sample("shd_1").store_text


def test_an_unknown_or_second_user_arm_is_refused():
    registry, rows, _ = _registry()
    assert not registry.add_primary("shd_unknown", PRIMARY, primary_request_id="req_x")
    registry.open("shd_1", _sample(), wait_s=60)
    assert registry.add_primary("shd_1", PRIMARY, primary_request_id="req_1")
    # A second row of the same request, as an observation that failed after
    # its row logs, is not its arm.
    assert not registry.add_primary(
        "shd_1", ArmOutcome(status_code=500), primary_request_id="req_1"
    )
    registry.add_shadow("shd_1", SHADOW, sample=_sample())
    assert rows[0].primary == PRIMARY


def test_a_request_that_ended_with_an_error_and_no_row_is_paired_with_how_it_ended():
    registry, rows, _ = _registry()
    registry.open("shd_1", _sample(), wait_s=60)
    failed = ArmOutcome(status_code=503, error="AllCircuitsOpenError: every route is down")
    registry.primary_ended("shd_1", grace_s=30, arm=failed)
    registry.add_shadow("shd_1", SHADOW, sample=_sample())
    [row] = rows
    assert (row.primary, row.shadow) == (failed, SHADOW)
    # No row was logged: there is no request id to name.
    assert row.primary_request_id is None


def test_a_row_that_came_first_wins_over_how_the_request_ended():
    registry, rows, _ = _registry()
    registry.open("shd_1", _sample(), wait_s=60)
    registry.add_primary("shd_1", PRIMARY, primary_request_id="req_1")
    registry.primary_ended("shd_1", grace_s=30, arm=ArmOutcome(status_code=500))
    registry.add_shadow("shd_1", SHADOW, sample=_sample())
    assert rows[0].primary == PRIMARY


def test_a_request_over_without_its_row_waits_only_the_grace():
    registry, _rows, clock = _registry()
    registry.open("shd_1", _sample(), wait_s=3600)
    registry.add_shadow("shd_1", SHADOW, sample=_sample())
    registry.primary_ended("shd_1", grace_s=30)
    clock.now = 29
    assert registry.sweep() == 0
    clock.now = 31
    assert registry.sweep() == 1
    assert "shd_1" not in registry
    # A row logged within the grace, as one of a stream that closed once its
    # client had gone, still completes the sample.
    registry.open("shd_2", _sample("shd_2"), wait_s=3600)
    registry.primary_ended("shd_2", grace_s=30)
    clock.now = 45
    assert registry.add_primary("shd_2", PRIMARY, primary_request_id="req_2")
    # The grace never lengthens a shorter wait.
    registry.open("shd_3", _sample("shd_3"), wait_s=5)
    registry.primary_ended("shd_3", grace_s=30)
    clock.now = 51
    assert registry.sweep() == 1
    assert "shd_3" not in registry


def test_overdue_samples_are_written_as_they_stand():
    registry, rows, clock = _registry()
    registry.open_declined("shd_1", _sample("shd_1", decline_reason="global_cap"), wait_s=10)
    registry.open("shd_2", _sample("shd_2"), wait_s=10)
    registry.add_primary("shd_2", PRIMARY, primary_request_id="req_2")
    registry.open("shd_3", _sample("shd_3"), wait_s=10)
    registry.add_shadow("shd_3", SHADOW, sample=_sample("shd_3"))
    registry.open("shd_4", _sample("shd_4"), wait_s=100)
    assert len(rows) == 1  # shd_3's shadow side
    clock.now = 10
    assert registry.sweep() == 3
    written = {row.shadow_request_id: row for row in rows[1:]}
    # The decline and the user's arm without a shadow are written; the shadow
    # whose user never logged was written already.
    assert set(written) == {"shd_1", "shd_2"}
    assert written["shd_1"].decline_reason == "global_cap"
    assert written["shd_2"].primary == PRIMARY
    assert "shd_4" in registry


def test_a_shadow_ending_after_its_sample_was_swept_is_still_written():
    registry, rows, clock = _registry()
    registry.open("shd_1", _sample(), wait_s=1)
    clock.now = 2
    registry.sweep()
    registry.add_shadow("shd_1", SHADOW, sample=_sample())
    assert rows[-1].shadow == SHADOW


def test_the_registry_is_bounded_and_flushes_at_stop():
    registry, rows, _ = _registry(max_pending=2)
    assert registry.open("shd_1", _sample(), wait_s=60)
    assert registry.open("shd_2", _sample("shd_2"), wait_s=60)
    assert registry.full
    assert not registry.open("shd_3", _sample("shd_3"), wait_s=60)
    assert not registry.open_declined("shd_3", _sample("shd_3", decline_reason="x"), wait_s=60)
    registry.add_primary("shd_1", PRIMARY, primary_request_id="req_1")
    assert registry.flush() == 2
    assert len(registry) == 0
    assert {row.shadow_request_id for row in rows} == {"shd_1", "shd_2"}
    # An id already open is not opened again.
    assert registry.open("shd_5", _sample("shd_5"), wait_s=60)
    assert not registry.open("shd_5", _sample("shd_5"), wait_s=60)
