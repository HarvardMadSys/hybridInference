"""``tests.fixtures.timing.untraced`` removes this thread's tracer and puts it back."""

from __future__ import annotations

import sys

import pytest

from tests.fixtures.timing import untraced

pytestmark = pytest.mark.unit


def _tracer(frame, event, arg):
    return None


@pytest.fixture
def own_tracer():
    """Install a tracer of the test's own for its duration, whatever ran before."""
    previous = sys.gettrace()
    sys.settrace(_tracer)
    try:
        yield
    finally:
        sys.settrace(previous)


@pytest.mark.usefixtures("own_tracer")
def test_the_block_runs_untraced_and_restores_the_tracer():
    with untraced():
        assert sys.gettrace() is None
    assert sys.gettrace() is _tracer


@pytest.mark.usefixtures("own_tracer")
def test_the_tracer_comes_back_when_the_block_raises():
    with pytest.raises(RuntimeError), untraced():
        raise RuntimeError
    assert sys.gettrace() is _tracer
