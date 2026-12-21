"""What the gateway tells an engine's admission process about a request.

Four headers, read from the request context as the adapter sends: how long the
request has been here, the cloud's first-token time, the caller's session and
the gateway's id for the request. They go to a route that declared the process
and to no other, and the held time counts from the moment the outermost
middleware saw the request.
"""

from __future__ import annotations

import json
import logging
import math
from unittest.mock import MagicMock

import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.engine_admission import (
    ELAPSED_HEADER,
    REMOTE_TTFT_FIXED_HEADER,
    REMOTE_TTFT_HEADER,
    REMOTE_TTFT_PER_TOKEN_HEADER,
    AdmissionTerms,
    admission_context,
    admission_headers,
)
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.utils import context as req_ctx
from serving.utils.logging import JsonFormatter, PlainFormatter


@pytest.fixture(autouse=True)
def _clean_context():
    req_ctx.set({})
    yield
    req_ctx.set({})


def _adapter(*, admission: str | None, **config) -> OpenAICompatAdapter:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="qwen-local",
            name="Qwen local",
            provider="sglang",
            base_url="http://mock.local/v1",
            provider_model_id="qwen-local",
            admission=admission,
            **config,
        )
    )
    adapter.http = MagicMock()
    return adapter


def test_the_held_time_counts_from_when_the_request_arrived():
    with req_ctx.push(**{req_ctx.REQUEST_RECEIVED: 100.0}):
        assert admission_headers(now=100.25)[ELAPSED_HEADER] == "250.000"
        # A clock that read earlier than the arrival is no negative duration.
        assert admission_headers(now=99.0)[ELAPSED_HEADER] == "0.000"


def test_no_cloud_route_is_said_as_inf():
    with req_ctx.push(**admission_context(AdmissionTerms(remote_ttft_ms=math.inf))):
        assert admission_headers() == {REMOTE_TTFT_HEADER: "inf"}


@pytest.mark.parametrize("value", ["", "   ", "line\nbreak", "café", "x" * 129, 7, None])
def test_an_id_a_header_cannot_carry_is_left_out(value):
    terms = AdmissionTerms(remote_ttft_ms=1.0, session_id=value, request_id=value)
    with req_ctx.push(**admission_context(terms)):
        assert admission_headers() == {REMOTE_TTFT_HEADER: "1.000"}


@pytest.mark.parametrize("remote_ttft_ms", [math.nan, -1.0])
def test_a_cloud_time_that_is_no_duration_is_left_out(remote_ttft_ms):
    with req_ctx.push(**admission_context(AdmissionTerms(remote_ttft_ms=remote_ttft_ms))):
        assert admission_headers() == {}


def _printed(caplog: pytest.LogCaptureFixture) -> tuple[str, dict]:
    """The one dispatch logged, as each formatter writes it: only that can be read later."""
    (record,) = [r for r in caplog.records if r.getMessage() == "engine_admission_sent"]
    return PlainFormatter(fmt="%(message)s").format(record), json.loads(
        JsonFormatter().format(record)
    )


def test_a_dispatch_is_logged_with_what_the_process_was_told(caplog):
    # The process keeps neither number -- it folds them into its own arrival
    # time and cutoff -- so this line is the only record of what it was told.
    terms = AdmissionTerms(
        remote_ttft_ms=412.3456, session_id="sess-1", request_id="req-9", prompt_tokens=2500
    )
    with (
        caplog.at_level(logging.INFO, logger="serving.adapters.engine_admission"),
        req_ctx.push(**admission_context(terms), **{req_ctx.REQUEST_RECEIVED: 10.0}),
    ):
        headers = admission_headers(now=10.004)

    plain, as_json = _printed(caplog)
    told = {
        "request_id": "req-9",
        "session_id": "sess-1",
        "elapsed_ms": float(headers[ELAPSED_HEADER]),
        "remote_ttft_ms": float(headers[REMOTE_TTFT_HEADER]),
        "estimated_prompt_tokens": 2500,
    }
    assert told["elapsed_ms"] == 4.0 and told["remote_ttft_ms"] == 412.346
    for key, value in told.items():
        assert as_json[key] == value
        assert f"{key}={json.dumps(value)}" in plain


#: A provider line as a Nimbus profile holds it: milliseconds, and milliseconds per token.
LINE = {"remote_ttft_fixed_ms": 767.9, "remote_ttft_per_token_ms": 0.040561}


@pytest.mark.parametrize(
    "terms",
    [
        # No cloud route takes the request: there is no line to count.
        AdmissionTerms(remote_ttft_ms=math.inf, **LINE),
        # Half a line, or a term that is no duration, says nothing.
        AdmissionTerms(remote_ttft_ms=500.0, remote_ttft_fixed_ms=767.9),
        AdmissionTerms(remote_ttft_ms=500.0, remote_ttft_per_token_ms=0.04),
        AdmissionTerms(
            remote_ttft_ms=500.0, remote_ttft_fixed_ms=-1.0, remote_ttft_per_token_ms=0.04
        ),
        AdmissionTerms(
            remote_ttft_ms=500.0, remote_ttft_fixed_ms=767.9, remote_ttft_per_token_ms=math.nan
        ),
        AdmissionTerms(remote_ttft_ms=500.0),
    ],
)
def test_no_line_is_sent_that_the_process_could_not_count(terms):
    with req_ctx.push(**admission_context(terms)):
        headers = admission_headers()

    assert REMOTE_TTFT_HEADER in headers
    assert REMOTE_TTFT_FIXED_HEADER not in headers
    assert REMOTE_TTFT_PER_TOKEN_HEADER not in headers


def test_a_dispatch_is_logged_with_the_line_it_was_sent(caplog):
    terms = AdmissionTerms(remote_ttft_ms=869.303, request_id="req-9", prompt_tokens=2500, **LINE)
    with (
        caplog.at_level(logging.INFO, logger="serving.adapters.engine_admission"),
        req_ctx.push(**admission_context(terms)),
    ):
        admission_headers()

    plain, as_json = _printed(caplog)
    for key, value in LINE.items():
        assert as_json[key] == value
        assert f"{key}={json.dumps(value)}" in plain


def test_a_dispatch_sent_no_line_is_logged_without_one(caplog):
    with (
        caplog.at_level(logging.INFO, logger="serving.adapters.engine_admission"),
        req_ctx.push(**admission_context(AdmissionTerms(remote_ttft_ms=500.0))),
    ):
        admission_headers()

    plain, as_json = _printed(caplog)
    for key in LINE:
        assert as_json[key] is None and key not in plain


def test_a_configured_header_cannot_stand_in_for_the_requests_own():
    adapter = _adapter(admission="nimbus", extra_headers={REMOTE_TTFT_HEADER: "0"})
    with req_ctx.push(**admission_context(AdmissionTerms(remote_ttft_ms=500.0))):
        assert adapter._build_headers()[REMOTE_TTFT_HEADER] == "500.000"
