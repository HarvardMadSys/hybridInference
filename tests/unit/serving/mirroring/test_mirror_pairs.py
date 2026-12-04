"""Pairing the arms of a sample into one row, whichever comes first."""

from __future__ import annotations

from serving.mirroring.pairs import PairRegistry
from serving.storage.traffic_mirror_store import ArmOutcome, MirrorOutcome, MirrorSample


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _sample(**fields) -> MirrorSample:
    base = {
        "test_id": "t1",
        "primary_request_id": "req_1",
        "source_model": "chat-a",
        "surface": "chat",
        "mirror_mode": "route",
        "mirror_target_model": "chat-a",
        "mirror_request_id": "mir_1",
    }
    return MirrorSample(**{**base, **fields})


PRIMARY = ArmOutcome(status_code=200, latency_ms=10)
MIRROR = MirrorOutcome(status="ok", latency_ms=20)


def _registry(**kwargs):
    rows: list[MirrorSample] = []
    clock = _Clock()
    return PairRegistry(rows.append, clock=clock, **kwargs), rows, clock


def test_the_user_first_then_the_copy_makes_one_row():
    registry, rows, _ = _registry()
    assert registry.open("req_1", _sample(), wait_s=60)
    assert registry.add_primary("req_1", PRIMARY)
    assert rows == []
    registry.add_mirror("req_1", MIRROR, sample=_sample())
    assert len(rows) == 1
    assert (rows[0].primary, rows[0].mirror) == (PRIMARY, MIRROR)
    assert len(registry) == 0


def test_the_copy_first_is_written_at_once_and_completed_by_the_user():
    registry, rows, _ = _registry()
    registry.open("req_1", _sample(prompt_text="the prompt", store_text=True), wait_s=60)
    registry.add_mirror("req_1", MIRROR, sample=_sample())
    assert len(rows) == 1
    assert (rows[0].primary, rows[0].mirror) == (None, MIRROR)
    assert rows[0].prompt_text == "the prompt"
    assert registry.add_primary("req_1", PRIMARY)
    assert len(rows) == 2
    # The completing write carries the user's arm and nothing written already.
    assert (rows[1].primary, rows[1].mirror, rows[1].prompt_text) == (PRIMARY, None, None)
    assert len(registry) == 0


def test_a_declined_sample_waits_only_for_the_user():
    registry, rows, _ = _registry()
    assert registry.open_declined("req_1", _sample(decline_reason="test_cap"), wait_s=60)
    assert registry.add_primary("req_1", PRIMARY)
    assert len(rows) == 1
    assert rows[0].decline_reason == "test_cap"
    assert rows[0].primary == PRIMARY


def test_an_open_sample_can_be_read_back():
    registry, _, _ = _registry()
    assert registry.sample("req_1") is None
    registry.open("req_1", _sample(store_text=True), wait_s=60)
    assert registry.sample("req_1").store_text


def test_an_unknown_or_second_user_arm_is_refused():
    registry, rows, _ = _registry()
    assert not registry.add_primary("req_unknown", PRIMARY)
    registry.open("req_1", _sample(), wait_s=60)
    assert registry.add_primary("req_1", PRIMARY)
    assert not registry.add_primary("req_1", ArmOutcome(status_code=499))
    registry.add_mirror("req_1", MIRROR, sample=_sample())
    assert rows[0].primary == PRIMARY


def test_overdue_samples_are_written_as_they_stand():
    registry, rows, clock = _registry()
    registry.open_declined("req_1", _sample(decline_reason="global_cap"), wait_s=10)
    registry.open("req_2", _sample(primary_request_id="req_2"), wait_s=10)
    registry.add_primary("req_2", PRIMARY)
    registry.open("req_3", _sample(primary_request_id="req_3"), wait_s=10)
    registry.add_mirror("req_3", MIRROR, sample=_sample(primary_request_id="req_3"))
    registry.open("req_4", _sample(primary_request_id="req_4"), wait_s=100)
    assert len(rows) == 1  # req_3's copy side
    clock.now = 10
    assert registry.sweep() == 3
    written = {row.primary_request_id: row for row in rows[1:]}
    # The decline and the user's arm without a copy are written; the copy
    # whose user never logged was written already.
    assert set(written) == {"req_1", "req_2"}
    assert written["req_1"].decline_reason == "global_cap"
    assert written["req_2"].primary == PRIMARY
    assert "req_4" in registry


def test_a_copy_ending_after_its_sample_was_swept_is_still_written():
    registry, rows, clock = _registry()
    registry.open("req_1", _sample(), wait_s=1)
    clock.now = 2
    registry.sweep()
    registry.add_mirror("req_1", MIRROR, sample=_sample())
    assert rows[-1].mirror == MIRROR


def test_the_registry_is_bounded_and_flushes_at_stop():
    registry, rows, _ = _registry(max_pending=2)
    assert registry.open("req_1", _sample(), wait_s=60)
    assert registry.open("req_2", _sample(primary_request_id="req_2"), wait_s=60)
    assert registry.full
    assert not registry.open("req_3", _sample(primary_request_id="req_3"), wait_s=60)
    assert not registry.open_declined("req_3", _sample(decline_reason="x"), wait_s=60)
    # An id already open is not opened again.
    registry.add_primary("req_1", PRIMARY)
    assert registry.flush() == 2
    assert len(registry) == 0
    assert {row.primary_request_id for row in rows} == {"req_1", "req_2"}
