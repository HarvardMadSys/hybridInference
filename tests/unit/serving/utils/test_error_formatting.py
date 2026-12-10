"""Unit tests for operator-facing error text written to ``api_logs.error``."""

from __future__ import annotations

import time
from types import SimpleNamespace

import aiohttp
import pytest
from pydantic import BaseModel, Field, ValidationError, field_validator

from serving.exceptions import (
    MODEL_QUEUED_ERROR_PREFIX,
    UpstreamModelQueued,
    is_model_queued_log_error,
    not_model_queued_log_sql,
)
from serving.utils import errors as errors_module
from serving.utils.errors import (
    ECHOED_VALUE_MAX_CHARS,
    categorize_exception,
    echoed_value,
    format_exception_for_db,
    summarize_validation_error,
)


@pytest.mark.unit
def test_exception_type_is_recorded():
    """An unattributable message is what made #1361 ungreppable.

    ``IndexError('list index out of range')`` used to record exactly that
    string: no type, no module, no frame. 7,291 rows of it, and searching
    production for the phrase found nothing that named the code at fault.
    """
    assert (
        format_exception_for_db(IndexError("list index out of range"))
        == "IndexError: list index out of range"
    )


@pytest.mark.unit
def test_message_less_exception_still_identifiable():
    """The pre-existing fallback for CancelledError/GeneratorExit is preserved."""
    assert format_exception_for_db(RuntimeError()) == "RuntimeError"


@pytest.mark.unit
def test_upstream_body_still_appended():
    exc = ValueError("bad gateway")
    exc.error_body = '{"detail":"upstream said no"}'
    out = format_exception_for_db(exc)
    assert out.startswith("ValueError: bad gateway")
    assert "upstream said no" in out


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        ('api_key="sk-secret-value"', "sk-secret-value"),
        ("token: plain-value", "plain-value"),
        # A keyed Bearer credential used to survive redaction entirely: the
        # value pattern stops at whitespace, so it replaced only the word
        # "Bearer" and wrote the token itself to api_logs.error. _BEARER_RE
        # could not catch the remainder either, because the word it keys on
        # had just been substituted away.
        ("Authorization: Bearer abc123.def456", "abc123.def456"),
        ("authorization=Bearer sk-live-9999", "sk-live-9999"),
        # An unkeyed Bearer token stays _BEARER_RE's job.
        ("Bearer loose-token-here", "loose-token-here"),
    ],
)
def test_credentials_are_redacted(raw, secret):
    out = format_exception_for_db(ValueError(raw))
    assert "REDACTED" in out
    assert secret not in out


@pytest.mark.unit
def test_truncation_cap_respected():
    out = format_exception_for_db(ValueError("x" * 9000), max_len=100)
    assert len(out) == 100
    assert out.endswith("...[truncated]")


@pytest.mark.unit
def test_categorization_reads_the_type_as_before():
    """categorize_exception already prefixed the type itself; unchanged here."""
    assert categorize_exception(TimeoutError("nope")) == "timeout"
    assert categorize_exception(IndexError("list index out of range")) == "unknown"


class _Item(BaseModel):
    label: str
    count: int


class _Body(BaseModel):
    name: str
    size: int = Field(ge=1)
    color: str = "red"
    stop: str | list[str] | None = None
    items: list[_Item] = []

    @field_validator("color")
    @classmethod
    def _known(cls, value: str) -> str:
        if value not in {"red", "blue"}:
            raise ValueError("must be red or blue")
        return value


def _summary(data: object) -> str:
    with pytest.raises(ValidationError) as caught:
        _Body.model_validate(data)
    return summarize_validation_error(caught.value, data)


@pytest.mark.unit
def test_validation_summary_names_the_field_and_the_problem():
    assert _summary({"size": 2}) == "name: Field required"


@pytest.mark.unit
def test_validation_summary_counts_the_problems_it_does_not_name():
    assert _summary({}) == "name: Field required (and 1 more)"


@pytest.mark.unit
def test_validation_summary_drops_the_value_error_prefix_and_the_input():
    text = _summary({"name": "n", "size": 1, "color": "secret-green"})
    assert text == "color: must be red or blue"
    assert "secret-green" not in text


@pytest.mark.unit
def test_validation_summary_of_a_whole_body_has_no_location():
    assert _summary([1, 2]).startswith("Input should be a valid")


@pytest.mark.unit
def test_validation_summary_names_a_union_field_once_with_its_alternatives():
    """Pydantic's union members (``stop.str``, ``stop.list[str]``) are not fields."""
    assert _summary({"name": "n", "size": 1, "stop": 5}) == (
        "stop: Input should be a valid string or list"
    )


@pytest.mark.unit
def test_validation_summary_keeps_list_positions_and_nested_fields():
    data = {"name": "n", "size": 1, "items": [{"label": "a", "count": 1}, {"count": "x"}]}
    assert _summary(data) == "items.1.label: Field required (and 1 more)"


class _Many(BaseModel):
    values: list[int]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("count", "suffix"), [(2, " (and 1 more)"), (64, " (and 63 more)"), (65, " (and more)")]
)
def test_validation_summary_reads_only_the_first_errors(monkeypatch, count: int, suffix: str):
    """A body can fail once per element: past the first 64 errors, none is read."""
    data = {"values": ["x"] * count}
    with pytest.raises(ValidationError) as caught:
        _Many.model_validate(data)
    read: list[tuple] = []
    locate = errors_module._input_location

    def counted(data: object, loc: tuple, **kwargs: object) -> str:
        read.append(loc)
        return locate(data, loc, **kwargs)

    monkeypatch.setattr(errors_module, "_input_location", counted)
    assert summarize_validation_error(caught.value, data) == (
        "values.0: Input should be a valid integer, unable to parse string as an integer" + suffix
    )
    assert len(read) == min(count, 64)


@pytest.mark.unit
def test_validation_summary_does_not_merge_sibling_fields():
    """Two problems under one parent stay two, unlike a union's alternatives."""
    assert _summary({"name": "n", "size": 1, "items": [{}]}) == (
        "items.0.label: Field required (and 1 more)"
    )


@pytest.mark.unit
def test_a_model_queued_answer_is_told_apart_by_the_class_its_log_starts_with():
    """Log displays read a "model queued" 503 as a wait by its prefix; any other 503 fails."""
    request_info = SimpleNamespace(real_url="http://upstream/v1/chat/completions")
    queued = UpstreamModelQueued(
        request_info=request_info, history=(), status=503, message="Service Unavailable"
    )
    queued.error_body = '{"error": {"type": "model_queued", "code": "model_queued"}}'
    other = aiohttp.ClientResponseError(
        request_info=request_info, history=(), status=503, message="Service Unavailable"
    )

    logged = format_exception_for_db(queued)
    assert logged.startswith(MODEL_QUEUED_ERROR_PREFIX)
    assert is_model_queued_log_error(logged)
    assert not is_model_queued_log_error(format_exception_for_db(other))
    assert not is_model_queued_log_error(None)
    assert not_model_queued_log_sql("l.") == (
        "(l.error IS NULL OR l.error NOT LIKE 'UpstreamModelQueued:%')"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    ["max", "", "it's", 5, 1.5, True, None, ["low", 1], {"effort": [1, {"x": None}]}, [], {}],
)
def test_a_short_value_is_echoed_as_its_repr(value):
    assert echoed_value(value) == repr(value)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("make", "start"),
    [
        (lambda: " " * 16_000, "'   "),
        (lambda: "x" * 100, "'xxx"),
        (lambda: ["y" * 100], "['yyy"),
        (lambda: {"k" * 100: 1}, "{'kkk"),
        (lambda: list(range(1_000_000)), "[0, 1, 2, "),
        (lambda: {str(i): i for i in range(100_000)}, "{'0': 0, '1': 1, "),
    ],
    ids=["spaces", "text", "list of text", "dict key", "long list", "long dict"],
)
def test_a_long_value_is_echoed_cut_to_a_bound(make, start):
    """A value a client sent is named by its start: no more of it is read than is shown."""
    value = make()

    started = time.thread_time()
    echoed = echoed_value(value)
    elapsed = time.thread_time() - started

    assert len(echoed) == ECHOED_VALUE_MAX_CHARS
    assert echoed.startswith(start)
    assert echoed.endswith("…")
    assert elapsed < 0.01


@pytest.mark.unit
def test_a_deeply_nested_value_is_echoed_without_walking_it_all():
    nested: list = []
    for _ in range(100_000):
        nested = [nested]

    echoed = echoed_value(nested)

    assert echoed == "[" * (ECHOED_VALUE_MAX_CHARS - 1) + "…"
