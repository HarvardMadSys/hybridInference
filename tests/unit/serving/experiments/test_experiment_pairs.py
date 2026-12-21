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
