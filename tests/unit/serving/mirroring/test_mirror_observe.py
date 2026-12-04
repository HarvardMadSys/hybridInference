"""Reading how each arm ended: the copy's frames, reply or exception, and the user's row."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal

import aiohttp
import multidict
import pytest
import yarl

from routing.routers import AllCircuitsOpenError
from serving.adapters.key_pool import KeyPoolExhausted, KeyPoolRoleRestricted
from serving.adapters.upstream_limiter import (
    EngineDeclined,
    UpstreamQueueWaitExpired,
    UpstreamSaturated,
)
from serving.exceptions import UpstreamStreamIdleError
from serving.mirroring import observe
from serving.mirroring.observe import (
    StreamObserver,
    classify_failure,
    counts_against_target,
    mirror_failure_outcome,
    mirror_reply_outcome,
    mirror_stream_outcome,
    primary_outcome,
)
from serving.storage.traffic_mirror_store import MirrorOutcome

PRICING = {"prompt": "1.0", "completion": "2.0"}


def _frame(chunk: dict) -> str:
    return f"data: {json.dumps(chunk)}\n\n"


def _delta(**delta) -> str:
    return _frame({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]})


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_a_stream_is_read_as_the_users_stream_reads_it():
    clock = _Clock()
    observer = StreamObserver(clock=clock)
    observer.feed(_frame({"choices": [], "_routing": {"endpoint_id": "b:1", "pricing": PRICING}}))
    observer.feed(": keep-alive\n\n")
    clock.now = 100.5
    observer.feed(_delta(role="assistant"))
    assert observer.first_output_at is None
    clock.now = 101.0
    observer.feed(_delta(content="Hel"))
    clock.now = 102.0
    observer.feed(_delta(content="lo").encode())
    observer.feed(
        _frame(
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
                "_routing": {"provider": "b"},
            }
        )
    )
    observer.feed("data: [DONE]\n\n")
    observer.feed("data: {not json\n\n")

    assert observer.first_output_at == 101.0
    assert observer.done
    assert observer.routing == {"endpoint_id": "b:1", "pricing": PRICING, "provider": "b"}
    outcome, answer = mirror_stream_outcome(
        observer,
        sent_at=100.0,
        ended_at=103.0,
        endpoint_id=None,
        served_model_id="chat-b",
        pricing=None,
        started_after_ms=4,
    )
    assert (answer.text, answer.chars) == ("Hello", 5)
    assert outcome.status == "ok"
    assert outcome.status_code == 200
    assert (outcome.latency_ms, outcome.ttft_ms) == (3000, 1000)
    assert outcome.endpoint_id == "b:1"
    assert outcome.finish_reason == "stop"
    assert (outcome.prompt_tokens, outcome.completion_tokens) == (1000, 500)
    # 1000 * 1.0 + 500 * 2.0 per million tokens.
    assert Decimal(str(outcome.cost_usd)) == Decimal("0.002")
    assert outcome.started_after_ms == 4


def test_the_answer_falls_back_to_reasoning_then_to_a_tool_call():
    observer = StreamObserver()
    observer.feed(_delta(reasoning="thinking"))
    assert observer.answer().text == "thinking"
    observer.feed(_delta(content="answer"))
    assert observer.answer().text == "answer"

    tools = StreamObserver()
    tools.feed(_delta(tool_calls=[{"index": 0, "function": {"name": "f"}}]))
    assert tools.first_output_at is not None
    assert tools.answer().text == "[tool_call]"
    assert StreamObserver().answer().text is None


def test_a_long_answer_is_kept_only_so_far_but_counted_in_full():
    observer = StreamObserver(answer_limit=4)
    for piece in ("ab", "cd", "ef"):
        observer.feed(_delta(content=piece))
    answer = observer.answer()
    assert (answer.text, answer.chars) == ("abcd", 6)


def test_an_error_frame_fails_the_stream():
    observer = StreamObserver()
    observer.feed(_delta(content="par"))
    observer.feed(_frame({"error": {"message": "upstream broke"}}))
    outcome, _ = mirror_stream_outcome(
        observer,
        sent_at=0.0,
        ended_at=1.0,
        endpoint_id="b:1",
        served_model_id="chat-b",
        pricing=PRICING,
        started_after_ms=0,
    )
    assert (outcome.status, outcome.error_class, outcome.error) == (
        "error",
        "stream_error",
        "upstream broke",
    )


def test_a_reply_is_read_with_its_routing_and_usage():
    reply = {
        "choices": [{"message": {"content": "Hi"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "_routing": {"endpoint_id": "b:2", "pricing": {"prompt": "0", "completion": "0"}},
    }
    outcome, answer = mirror_reply_outcome(
        reply,
        sent_at=10.0,
        ended_at=10.25,
        endpoint_id="b:1",
        served_model_id="chat-b",
        pricing=PRICING,
        started_after_ms=1,
    )
    assert (answer.text, answer.chars) == ("Hi", 2)
    assert outcome.endpoint_id == "b:2"
    assert outcome.latency_ms == 250
    assert outcome.ttft_ms is None
    assert outcome.finish_reason == "length"
    # The routing's own price, which is zero.
    assert Decimal(str(outcome.cost_usd)) == 0


@pytest.mark.parametrize(
    ("exc", "status", "error_class"),
    [
        (TimeoutError(), "timeout", "timeout"),
        (asyncio.CancelledError(), "cancelled", "cancelled"),
        (UpstreamStreamIdleError(30.0), "timeout", "stream_idle"),
        (KeyPoolRoleRestricted("tier"), "not_sent", "key_pool_role_restricted"),
        (KeyPoolExhausted("muted"), "no_capacity", "key_pool_exhausted"),
        (UpstreamQueueWaitExpired("busy"), "no_capacity", "upstream_busy"),
        (UpstreamSaturated("full"), "no_capacity", "upstream_saturated"),
        (EngineDeclined("declined"), "no_capacity", "engine_declined"),
        (AllCircuitsOpenError("open"), "no_capacity", "all_circuits_open"),
        (aiohttp.ClientConnectionError(), "error", "connection"),
        (aiohttp.ClientPayloadError(), "error", "client_error"),
        (ValueError("bug"), "error", "ValueError"),
    ],
)
def test_each_failure_is_classed(exc, status, error_class):
    failure = classify_failure(exc)
    assert (failure.status, failure.error_class) == (status, error_class)


def test_an_http_error_keeps_its_status():
    request = aiohttp.RequestInfo(
        url=yarl.URL("https://b.example.test/v1/chat?api_key=sk-secret"),
        method="POST",
        headers=multidict.CIMultiDictProxy(multidict.CIMultiDict()),
        real_url=yarl.URL("https://b.example.test/v1/chat?api_key=sk-secret"),
    )
    exc = aiohttp.ClientResponseError(request, (), status=503, message="down")
    failure = classify_failure(exc)
    assert (failure.status, failure.error_class, failure.status_code) == ("error", "http_503", 503)
    outcome = mirror_failure_outcome(
        exc,
        sent_at=1.0,
        ended_at=1.5,
        endpoint_id="b:1",
        served_model_id="chat-b",
        started_after_ms=2,
    )
    assert outcome.latency_ms == 500
    assert outcome.status_code == 503
    assert "down" in outcome.error
    # Recorded as api_logs records an error: credentials redacted.
    assert "sk-secret" not in outcome.error


def test_an_exception_that_cannot_describe_itself_is_named():
    exc = aiohttp.ClientResponseError(None, (), status=500, message="broken")
    outcome = mirror_failure_outcome(
        exc, sent_at=None, ended_at=1.0, endpoint_id=None, served_model_id=None, started_after_ms=0
    )
    assert outcome.error == "ClientResponseError"
    assert outcome.latency_ms is None


@pytest.mark.parametrize(
    ("status", "code", "error_class", "verdict"),
    [
        ("ok", 200, None, False),
        ("timeout", None, "timeout", True),
        ("no_capacity", None, "upstream_busy", True),
        ("error", None, "connection", True),
        ("error", None, "client_error", True),
        ("error", None, "stream_error", True),
        ("error", 429, "http_429", True),
        ("error", 500, "http_500", True),
        ("error", 400, "http_400", None),
        ("error", 413, "http_413", None),
        # A local failure, before or without anything the target did.
        ("error", None, "ValueError", None),
        ("error", None, "unreadable", None),
        ("cancelled", None, "draining", None),
        ("not_sent", None, "key_pool_role_restricted", None),
        ("not_sent", 400, "remote_media_refused", None),
    ],
)
def test_what_backs_a_target_off(status, code, error_class, verdict):
    outcome = MirrorOutcome(status=status, status_code=code, error_class=error_class)
    assert counts_against_target(outcome) is verdict


def test_the_users_arm_is_read_from_its_logged_row():
    outcome, answer = primary_outcome(
        {
            "request_id": "req_1",
            "model_id": "chat-a",
            "response": {"choices": [{"message": {"content": "Hello"}, "finish_reason": "stop"}]},
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
            "latency_ms": 900,
            "ttft_ms": 120,
            "status_code": 200,
            "metadata": {"endpoint_id": "a:1", "traffic_mirror": {"test_id": "t"}},
            "pricing": PRICING,
        }
    )
    assert (answer.text, answer.chars) == ("Hello", 5)
    assert outcome.status_code == 200
    assert outcome.endpoint_id == "a:1"
    assert outcome.served_model_id == "chat-a"
    assert (outcome.latency_ms, outcome.ttft_ms) == (900, 120)
    assert Decimal(str(outcome.cost_usd)) == Decimal("0.002")
    assert outcome.finish_reason == "stop"


def test_a_failed_users_row_reads_as_a_failure():
    outcome, answer = primary_outcome(
        {
            "model_id": "chat-a",
            "response": None,
            "usage": None,
            "latency_ms": 30,
            "status_code": 502,
            "error": "Bad gateway",
            "metadata": {},
            "pricing": None,
        }
    )
    assert (outcome.status_code, outcome.error, outcome.cost_usd) == (502, "Bad gateway", None)
    assert answer.text is None


def test_a_cost_without_usage_or_price_is_unknown():
    assert observe.would_be_cost(None, PRICING) is None
    assert observe.would_be_cost({"prompt_tokens": 1}, None) is None
    assert observe.would_be_cost({"prompt_tokens": 1}, {}) is None
