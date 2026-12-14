"""InteractiveLoad: in-flight interactive requests per model."""

from __future__ import annotations

from serving.batch.interactive_load import INTERACTIVE_LOAD, InteractiveLoad


def test_never_negative():
    load = InteractiveLoad()
    outer = load.track("a")
    inner = load.track("a")
    outer.__enter__()
    inner.__enter__()
    load._in_flight.clear()  # an exit with nothing counted must not go below zero

    inner.__exit__(None, None, None)
    outer.__exit__(None, None, None)

    assert load.in_flight("a") == 0


def test_process_wide_instance():
    assert isinstance(INTERACTIVE_LOAD, InteractiveLoad)
