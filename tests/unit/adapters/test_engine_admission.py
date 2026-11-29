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
import time
from unittest.mock import MagicMock

import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.engine_admission import (
    ELAPSED_HEADER,
    REMOTE_TTFT_FIXED_HEADER,
    REMOTE_TTFT_HEADER,
    REMOTE_TTFT_PER_TOKEN_HEADER,
    REQUEST_ID_HEADER,
    SESSION_HEADER,
    AdmissionTerms,
    admission_context,
    admission_headers,
)
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.servers.middleware.request_id import RequestIdMiddleware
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


def test_a_dispatch_nobody_described_has_no_cloud_behind_it():
    # A pinned request, or a model on another strategy: nothing takes the
    # request to the cloud on a decline, so the process is told there is none.
    assert admission_headers() == {REMOTE_TTFT_HEADER: "inf"}


def test_the_held_time_counts_from_when_the_request_arrived():
    with req_ctx.push(**{req_ctx.REQUEST_RECEIVED: 100.0}):
        assert admission_headers(now=100.25)[ELAPSED_HEADER] == "250.000"
        # A clock that read earlier than the arrival is no negative duration.
        assert admission_headers(now=99.0)[ELAPSED_HEADER] == "0.000"


def test_the_terms_a_router_pushed_become_headers():
    terms = AdmissionTerms(remote_ttft_ms=412.3456, session_id="sess-1", request_id="req-9")
    with req_ctx.push(**admission_context(terms), **{req_ctx.REQUEST_RECEIVED: 10.0}):
        headers = admission_headers(now=10.004)

    assert headers == {
        ELAPSED_HEADER: "4.000",
        REMOTE_TTFT_HEADER: "412.346",
        SESSION_HEADER: "sess-1",
        REQUEST_ID_HEADER: "req-9",
    }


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


def test_the_cloud_line_is_sent_whole_beside_the_time():
    # The time alone is this gateway's evaluation of the line at its estimate of
    # the prompt. The process counts the prompt exactly, so it is given the line.
    terms = AdmissionTerms(remote_ttft_ms=767.9 + 0.040561 * 2500, prompt_tokens=2500, **LINE)
    with req_ctx.push(**admission_context(terms)):
        headers = admission_headers()

    assert headers[REMOTE_TTFT_HEADER] == "869.303"
    # Written in full: three places would make 0.041 of the time per token, and
    # 66 ms of error on a 150k-token prompt.
    assert float(headers[REMOTE_TTFT_FIXED_HEADER]) == 767.9
    assert float(headers[REMOTE_TTFT_PER_TOKEN_HEADER]) == 0.040561


def test_the_line_gives_the_cutoff_the_process_would_count_itself():
    """A prompt whose byte estimate is off still gets deadline - line - margin.

    The process takes the deadline from its exact count and the cutoff from the
    cloud time. With the estimate's time the gap between the two is short by the
    estimate's error times the line's slope; with the line at the exact count it
    is the provider line and the margin, whatever the estimate missed.
    """
    exact, estimated = 156_000, 149_600  # the byte estimate, 4.1% low
    fixed_ms, per_token_ms, margin_ms = 767.9, 0.040561, 30.0
    terms = AdmissionTerms(
        remote_ttft_ms=fixed_ms + per_token_ms * estimated, prompt_tokens=estimated, **LINE
    )
    with req_ctx.push(**admission_context(terms)):
        headers = admission_headers()
    deadline = 100_000.0  # whatever the process's budget for 156k tokens gives

    def cutoff(remote_ms: float) -> float:
        # llm_nimbus.router.Router._admit
        return deadline - remote_ms - margin_ms

    from_line = cutoff(
        float(headers[REMOTE_TTFT_FIXED_HEADER])
        + float(headers[REMOTE_TTFT_PER_TOKEN_HEADER]) * exact
    )
    from_estimate = cutoff(float(headers[REMOTE_TTFT_HEADER]))

    provider_line = fixed_ms + per_token_ms * exact
    assert deadline - from_line == pytest.approx(provider_line + margin_ms, abs=1e-6)
    # The single number leaves the cutoff 260 ms late on this prompt.
    assert from_estimate - from_line == pytest.approx(per_token_ms * (exact - estimated), abs=1e-2)
    assert from_estimate - from_line > 250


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


def test_a_dispatch_nobody_described_is_logged_under_the_requests_own_id(caplog):
    with (
        caplog.at_level(logging.INFO, logger="serving.adapters.engine_admission"),
        req_ctx.push(request_id="req-ctx"),
    ):
        admission_headers()

    plain, as_json = _printed(caplog)
    assert as_json["request_id"] == "req-ctx"
    assert as_json["remote_ttft_ms"] == "inf"
    assert 'request_id="req-ctx"' in plain and 'remote_ttft_ms="inf"' in plain
    # No arrival time was known, so no held time was sent, and none is claimed.
    assert as_json["elapsed_ms"] is None and "elapsed_ms" not in plain


def test_only_a_route_that_declared_the_process_is_told():
    terms = AdmissionTerms(remote_ttft_ms=500.0, session_id="s", request_id="r")
    with req_ctx.push(**admission_context(terms), **{req_ctx.REQUEST_RECEIVED: time.monotonic()}):
        told = _adapter(admission="nimbus")._build_headers()
        untold = _adapter(admission=None)._build_headers()

    assert told[REMOTE_TTFT_HEADER] == "500.000"
    assert told[SESSION_HEADER] == "s"
    assert told[REQUEST_ID_HEADER] == "r"
    assert float(told[ELAPSED_HEADER]) >= 0.0
    for name in (REMOTE_TTFT_HEADER, ELAPSED_HEADER, SESSION_HEADER, REQUEST_ID_HEADER):
        assert name not in untold


def test_a_configured_header_cannot_stand_in_for_the_requests_own():
    adapter = _adapter(admission="nimbus", extra_headers={REMOTE_TTFT_HEADER: "0"})
    with req_ctx.push(**admission_context(AdmissionTerms(remote_ttft_ms=500.0))):
        assert adapter._build_headers()[REMOTE_TTFT_HEADER] == "500.000"


async def test_the_outermost_middleware_notes_when_a_request_arrived():
    seen: dict[str, float] = {}

    async def app(scope, receive, send):
        seen["received"] = req_ctx.get().get(req_ctx.REQUEST_RECEIVED)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        return None

    before = time.monotonic()
    scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
    await RequestIdMiddleware(app)(scope, receive, send)

    assert before <= seen["received"] <= time.monotonic()
    # Cleared with the rest of a request's own keys, so a scope that seeds
    # nothing cannot report the previous request's arrival as its own.
    assert req_ctx.REQUEST_RECEIVED in req_ctx.REQUEST_SCOPED_KEYS
