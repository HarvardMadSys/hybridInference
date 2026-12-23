"""``redact_text`` on text an outside writer chose: what it removes, and its cost."""

import time

import pytest

from serving.observability.alert_history.redaction import redact_text


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("api_key=abc123", "api_key=[redacted]"),
        ("upstream-client-secret: abc123 next", "upstream-client-secret: [redacted] next"),
        ('MY_LONG_NAME_TOKEN="a b"', "MY_LONG_NAME_TOKEN=[redacted]"),
        ("mail jane.doe+a@example.org now", "mail [redacted:email] now"),
        ("the-monkeys are fine", "the-monkeys are fine"),
    ],
)
def test_names_keep_their_text_and_values_do_not(text, kept):
    assert redact_text(text) == (kept, text != kept)


@pytest.mark.parametrize("text", ["a-" * 40_000, "a." * 40_000])
def test_a_run_of_separators_costs_linear_time(text):
    """Every separator is a word boundary: a pattern tried from each one is quadratic.

    At this length the quadratic patterns took minutes; the linear ones take
    milliseconds, so the bound holds on a slow, busy runner.
    """
    started = time.process_time()
    redact_text(text)
    assert time.process_time() - started < 5
