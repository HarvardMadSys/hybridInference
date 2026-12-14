"""Keeping a session on one model (``routing.model_selection.session``).

``continue_session`` is handed the candidates able to serve, best first, and the
session's stored state; it decides whether the session keeps its model. The
store remembers that state per session.
"""

from __future__ import annotations

import pytest

from routing.model_selection import (
    Candidate,
    SessionAction,
    SessionState,
    SessionStore,
    TurnKind,
    continue_session,
)

FIRST = Candidate("first")
SECOND = Candidate("second")
VERSION = "v1"


def _state(candidate: Candidate, *, version: str = VERSION, turns: int = 3, switches: int = 1):
    return SessionState(candidate, version, turns=turns, switches=switches)


def test_a_new_turn_returns_to_the_first_choice_once_it_is_back():
    order, action, state = continue_session(
        [FIRST, SECOND], _state(SECOND), TurnKind.NEW_TURN, VERSION
    )

    assert order == (FIRST, SECOND)
    assert action is SessionAction.TURN_SWITCH
    assert state == SessionState(FIRST, VERSION, turns=4, switches=2)


def test_a_new_turn_whose_model_cannot_serve_is_a_forced_switch():
    order, action, state = continue_session([SECOND], _state(FIRST), TurnKind.NEW_TURN, VERSION)

    assert order == (SECOND,)
    assert action is SessionAction.FORCED_SWITCH
    assert state == SessionState(SECOND, VERSION, turns=4, switches=2)


def test_state_from_another_version_is_not_inherited():
    """Another tier, or this tier's configuration changed: the session starts over."""
    order, action, state = continue_session(
        [FIRST, SECOND], _state(SECOND, version="other"), TurnKind.TOOL_CONTINUATION, VERSION
    )

    assert order == (FIRST, SECOND)
    assert action is SessionAction.NEW
    assert state == SessionState(FIRST, VERSION, turns=0, switches=0)


@pytest.mark.parametrize(
    ("stored", "turn", "action"),
    [
        (None, TurnKind.NEW_TURN, SessionAction.NEW),
        (_state(FIRST), TurnKind.TOOL_CONTINUATION, SessionAction.FORCED_SWITCH),
        (_state(FIRST), TurnKind.SIDE_CALL, SessionAction.SIDE_CALL),
    ],
)
def test_with_nothing_able_to_serve_the_stored_state_is_left_alone(stored, turn, action):
    order, got_action, state = continue_session([], stored, turn, VERSION)

    assert order == ()
    assert got_action is action
    assert state is None


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _store(clock: _Clock, *, idle: float = 60.0, capacity: int = 10) -> SessionStore:
    return SessionStore(idle_timeout_seconds=idle, max_sessions=capacity, time_source=clock)


def test_a_session_idle_past_the_timeout_is_forgotten():
    clock = _Clock()
    store = _store(clock, idle=60.0)
    store.put("s", _state(FIRST))

    clock.now += 60.0
    assert store.get("s") == _state(FIRST)
    clock.now += 0.1
    assert store.get("s") is None
    assert len(store) == 0


def test_storing_restarts_the_idle_timeout():
    clock = _Clock()
    store = _store(clock, idle=60.0)
    store.put("s", _state(FIRST))
    clock.now += 50.0
    store.put("s", _state(SECOND))
    clock.now += 50.0

    assert store.get("s") == _state(SECOND)


def test_storing_drops_expired_sessions_and_then_the_least_recent():
    clock = _Clock()
    store = _store(clock, idle=60.0, capacity=2)
    store.put("old", _state(FIRST))
    clock.now += 61.0
    store.put("a", _state(FIRST))

    assert len(store) == 1

    store.put("b", _state(FIRST))
    store.put("a", _state(SECOND))
    store.put("c", _state(FIRST))

    assert store.get("b") is None
    assert store.get("a") == _state(SECOND)
    assert store.get("c") == _state(FIRST)


@pytest.mark.parametrize(("idle", "capacity"), [(0, 10), (60, 0)])
def test_the_store_refuses_a_non_positive_bound(idle, capacity):
    with pytest.raises(ValueError):
        SessionStore(idle_timeout_seconds=idle, max_sessions=capacity)
