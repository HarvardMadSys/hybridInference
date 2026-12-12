"""Reading how each arm ended: from the row it logged, and from what ended it."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import aiohttp
import multidict
import pytest
import yarl
from fastapi import HTTPException

from routing.engine_wait import EngineWaitExpired
from routing.nimbus import NimbusRoutingError
from routing.routers import (
    AllCircuitsOpenError,
    TargetUnavailableError,
    UnsupportedInputModalityError,
)
from serving.adapters.anthropic_translator import openai_response_to_anthropic
from serving.adapters.key_pool import KeyPoolEmpty, KeyPoolExhausted, KeyPoolRoleRestricted
from serving.adapters.remote_media import RemoteMediaRefused
from serving.adapters.upstream_limiter import (
    EngineDeclined,
    UpstreamQueueWaitExpired,
    UpstreamSaturated,
)
from serving.exceptions import UpstreamModelQueued, UpstreamRequestTimedOut, UpstreamStreamIdleError
from serving.experiments import observe
from serving.experiments.observe import (
    NO_ANSWER,
    Failure,
    answer_of,
    cancelled_arm,
    classify_failure,
    counts_against_target,
    raised_arm,
    row_failed,
    row_outcome,
    shadow_outcome,
)
from serving.experiments.prompts import PromptNotEditable
from serving.storage.experiment_store import ArmOutcome, ShadowOutcome

PRICING = {"prompt": "1.0", "completion": "2.0"}


def _row(**changes) -> dict:
    """A row as ``CompletionsLogger.schedule_log`` is given it."""
    row = {
        "request_id": "req_1",
        "model_id": "chat-a",
        "response": {"choices": [{"message": {"content": "Hello"}, "finish_reason": "stop"}]},
        "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
        "latency_ms": 900,
        "ttft_ms": 120,
        "status_code": 200,
        "metadata": {"endpoint_id": "a:1", "experiment": {"id": "e1"}},
        "pricing": PRICING,
    }
    row.update(changes)
    return row


def _http_error(status: int, *, url: str = "https://b.example.test/v1/chat") -> Exception:
    request = aiohttp.RequestInfo(
        url=yarl.URL(url),
        method="POST",
        headers=multidict.CIMultiDictProxy(multidict.CIMultiDict()),
        real_url=yarl.URL(url),
    )
    return aiohttp.ClientResponseError(request, (), status=status, message="down")


def test_an_arm_is_read_from_its_logged_row():
    outcome, answer = row_outcome(_row())
    assert (answer.text, answer.chars) == ("Hello", 5)
    assert outcome.status_code == 200
    assert outcome.endpoint_id == "a:1"
    assert outcome.served_model_id == "chat-a"
    assert (outcome.latency_ms, outcome.ttft_ms) == (900, 120)
    assert (outcome.prompt_tokens, outcome.completion_tokens) == (1000, 500)
    # 1000 * 1.0 + 500 * 2.0 per million tokens.
    assert Decimal(str(outcome.cost_usd)) == Decimal("0.002")
    assert outcome.finish_reason == "stop"
    assert outcome.error is None


def test_the_served_model_wins_over_the_requested_one():
    outcome, _ = row_outcome(_row(served_model_id="chat-b"))
    assert outcome.served_model_id == "chat-b"


def _chat(**message) -> dict:
    """A chat reply, as a chat row logs its response."""
    return {
        "choices": [
            {"message": {"role": "assistant", **message}, "finish_reason": "tool_calls"},
        ]
    }


def _call(name: str, arguments: Any, *, call_id: str = "call_1") -> dict:
    """One tool call of a chat reply, with *arguments* as given: the API sends a JSON string."""
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def test_the_answer_falls_back_to_reasoning_without_content_or_a_tool_call():
    reasoning = {"choices": [{"message": {"content": None, "reasoning_content": "thinking"}}]}
    assert row_outcome(_row(response=reasoning))[1].text == "thinking"
    assert row_outcome(_row(response=None))[1].text is None
    assert answer_of("not a reply") == NO_ANSWER


def test_a_tool_call_is_kept_with_its_name_and_arguments():
    weather = _chat(content=None, tool_calls=[_call("get_weather", '{"city":"Paris"}')])
    outcome, answer = row_outcome(_row(response=weather))
    assert answer.text == '[tool_call] get_weather({"city": "Paris"})'
    assert answer.chars == len(answer.text)
    assert outcome.finish_reason == "tool_calls"


def test_the_content_comes_first_then_each_tool_call_on_a_line_of_its_own():
    both = _chat(
        content="Checking both.",
        reasoning_content="a plan",
        tool_calls=[_call("a", "{}"), _call("b", '{"x":[1,2]}', call_id="call_2")],
    )
    assert answer_of(both).text == (
        'Checking both.\n[tool_call] a({})\n[tool_call] b({"x": [1, 2]})'
    )


def test_the_reasoning_is_not_the_answer_of_a_reply_that_calls_a_tool():
    thought = _chat(content=None, reasoning_content="I should look", tool_calls=[_call("f", "{}")])
    assert answer_of(thought).text == "[tool_call] f({})"


def test_two_tool_calls_are_the_same_answer_only_with_the_same_name_and_arguments():
    paris = answer_of(_chat(tool_calls=[_call("get_weather", '{"city":"Paris"}')]))
    # Spaced otherwise by another engine, under another id, or sent as an
    # object rather than a string, as some engines send it: the same call.
    respaced = _call("get_weather", '{ "city" : "Paris" }', call_id="call_9")
    assert answer_of(_chat(tool_calls=[respaced])) == paris
    as_object = _call("get_weather", {"city": "Paris"})
    assert answer_of(_chat(tool_calls=[as_object])) == paris
    for other in (_call("get_weather", '{"city":"Lyon"}'), _call("get_time", '{"city":"Paris"}')):
        assert answer_of(_chat(tool_calls=[other])).text != paris.text


def test_arguments_that_are_not_json_are_kept_as_sent_and_missing_ones_read_as_empty():
    cut = '{"path": "a.txt", "content": "unfinished'
    assert answer_of(_chat(tool_calls=[_call("write", cut)])).text == f"[tool_call] write({cut})"
    for missing in ("", "  ", None):
        assert answer_of(_chat(tool_calls=[_call("now", missing)])).text == "[tool_call] now({})"
    # A call with no function at all is still a call.
    assert answer_of(_chat(tool_calls=[{"id": "call_1"}])).text == "[tool_call] ({})"


def test_arguments_nested_too_deep_are_kept_as_sent_or_marked():
    deep = "[" * 100_000 + "]" * 100_000
    assert answer_of(_chat(tool_calls=[_call("f", deep)])).text == f"[tool_call] f({deep})"
    # An object nested as deep cannot be written again; its call is still kept.
    nested: list = []
    for _ in range(100_000):
        nested = [nested]
    assert answer_of(_message({"type": "tool_use", "name": "f", "input": nested})).text == (
        f"[tool_call] f({observe.UNWRITABLE_ARGUMENTS})"
    )


def test_arguments_in_any_script_are_kept_as_written():
    greeting = _call("translate", '{"text": "\\u4f60\\u597d"}')
    assert answer_of(_chat(tool_calls=[greeting])).text == (
        '[tool_call] translate({"text": "你好"})'
    )


def _message(*content: dict, stop_reason: str | None = "end_turn") -> dict:
    """An Anthropic message, as a Messages row logs its response."""
    return {
        "type": "message",
        "role": "assistant",
        "content": list(content),
        "stop_reason": stop_reason,
    }


def test_an_anthropic_message_is_read_as_a_chat_reply_is():
    message = _message(
        {"type": "thinking", "thinking": "first"},
        {"type": "text", "text": "Hel"},
        {"type": "text", "text": "lo"},
    )
    outcome, answer = row_outcome(_row(response=message))
    # Its text blocks, joined, as the reply's content.
    assert (answer.text, answer.chars) == ("Hello", 5)
    # Its stop reason, kept as the API names it.
    assert outcome.finish_reason == "end_turn"
    assert row_outcome(_row(response=_message(stop_reason=None)))[0].finish_reason is None


def test_an_anthropic_answer_falls_back_to_thinking():
    thinking = _message({"type": "thinking", "thinking": "thinking"}, stop_reason="max_tokens")
    assert row_outcome(_row(response=thinking))[1].text == "thinking"
    assert row_outcome(_row(response=_message()))[1].text is None


def test_an_anthropic_tool_call_is_kept_where_its_block_stands():
    message = _message(
        {"type": "thinking", "thinking": "a plan"},
        {"type": "text", "text": "First "},
        {"type": "text", "text": "this."},
        {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Paris"}},
        {"type": "text", "text": "Then that."},
        {"type": "tool_use", "id": "toolu_2", "name": "now", "input": {}},
        stop_reason="tool_use",
    )
    outcome, answer = row_outcome(_row(response=message))
    assert answer.text == (
        'First this.\n[tool_call] get_weather({"city": "Paris"})\nThen that.\n[tool_call] now({})'
    )
    assert outcome.finish_reason == "tool_use"
    # A stream whose arguments never parsed logs them as they came.
    unparsed = _message({"type": "tool_use", "id": "toolu_1", "name": "f", "input": '{"x": 1'})
    assert answer_of(unparsed).text == '[tool_call] f({"x": 1)'


@pytest.mark.parametrize("arguments", ['{"city":"Paris"}', ""])
def test_a_reply_reads_alike_on_every_surface(arguments):
    # A Messages request an OpenAI-compatible engine serves logs the engine's
    # reply as the translation gives it: the same answer, so it hashes alike.
    chat = _chat(content="Let me check.", tool_calls=[_call("get_weather", arguments)])
    anthropic = openai_response_to_anthropic(chat, model="chat-a")
    assert any(block["type"] == "tool_use" for block in anthropic["content"])
    assert answer_of(anthropic) == answer_of(chat)


def test_a_failed_row_reads_as_a_failure():
    outcome, answer = row_outcome(
        _row(response=None, usage=None, status_code=502, error="Bad gateway", pricing=None)
    )
    assert (outcome.status_code, outcome.error, outcome.cost_usd) == (502, "Bad gateway", None)
    assert answer.text is None
    assert row_failed(outcome)
    assert row_failed(ArmOutcome(status_code=200, error="observation failed"))
    assert not row_failed(ArmOutcome(status_code=200))
    # A row that records no status and no error records no failure.
    assert not row_failed(ArmOutcome())


def test_malformed_fields_are_left_unknown():
    outcome, _ = row_outcome(
        _row(status_code=True, latency_ms="900", metadata=["x"], response="text", pricing="free")
    )
    assert (outcome.status_code, outcome.latency_ms, outcome.endpoint_id) == (None, None, None)
    assert outcome.finish_reason is None
    assert outcome.cost_usd is None


def test_a_cost_without_usage_or_price_is_unknown():
    assert observe.would_be_cost(None, PRICING) is None
    assert observe.would_be_cost({"prompt_tokens": 1}, None) is None
    assert observe.would_be_cost({"prompt_tokens": 1}, {}) is None


def test_a_shadow_that_logged_a_good_row_is_ok():
    outcome, answer = shadow_outcome(
        _row(metadata={"endpoint_id": "b:1"}, served_model_id="chat-b"), started_after_ms=4
    )
    assert isinstance(outcome, ShadowOutcome)
    assert (outcome.status, outcome.error_class, outcome.status_code) == ("ok", None, 200)
    assert (outcome.endpoint_id, outcome.served_model_id) == ("b:1", "chat-b")
    assert outcome.started_after_ms == 4
    assert answer.text == "Hello"


def test_a_shadow_sent_to_another_model_was_served_by_that_model():
    # The row names the model the request asked for.
    outcome, _ = shadow_outcome(_row(), served_model="chat-b")
    assert outcome.served_model_id == "chat-b"
    # A row that names the model that served it is read as it is.
    outcome, _ = shadow_outcome(_row(served_model_id="chat-c"), served_model="chat-b")
    assert outcome.served_model_id == "chat-c"
    # Nothing served a shadow that logged no row.
    outcome, _ = shadow_outcome(None, raised=ValueError("x"), served_model="chat-b")
    assert outcome.served_model_id is None


def test_a_shadows_error_row_is_read_from_its_status_or_from_what_its_target_raised():
    row = _row(response=None, status_code=503, error="upstream down")
    outcome, _ = shadow_outcome(row)
    assert (outcome.status, outcome.error_class, outcome.status_code) == ("error", "http_503", 503)
    assert outcome.error == "upstream down"
    # A stream turns its target's failure into an error row: the target's
    # exception, kept apart, says more.
    outcome, _ = shadow_outcome(row, target_error=UpstreamQueueWaitExpired("busy"))
    assert (outcome.status, outcome.error_class) == ("no_capacity", "upstream_busy")
    # An error with a 200 still fails.
    outcome, _ = shadow_outcome(_row(error="the observation failed"))
    assert (outcome.status, outcome.error_class, outcome.status_code) == ("error", "error", 200)


def test_a_shadow_that_raised_is_read_from_its_exception():
    outcome, _ = shadow_outcome(None, raised=_http_error(503, url="https://b.test/?api_key=sk-x"))
    assert (outcome.status, outcome.error_class, outcome.status_code) == ("error", "http_503", 503)
    assert "down" in outcome.error
    # Recorded as api_logs records an error: credentials redacted.
    assert "sk-x" not in outcome.error


def test_an_http_exception_raised_from_the_targets_failure_is_read_as_that_failure():
    try:
        try:
            raise UpstreamSaturated("full")
        except UpstreamSaturated as cause:
            raise HTTPException(status_code=503, detail="Service unavailable") from cause
    except HTTPException as exc:
        raised = exc
    outcome, _ = shadow_outcome(None, raised=raised)
    assert (outcome.status, outcome.error_class) == ("no_capacity", "upstream_saturated")
    # An error with no status of its own takes the HTTP status it was answered with.
    try:
        try:
            raise ValueError("bug")
        except ValueError as cause:
            raise HTTPException(status_code=500, detail="Internal error") from cause
    except HTTPException as exc:
        raised = exc
    failure = classify_failure(raised)
    assert (failure.status, failure.error_class, failure.status_code) == (
        "error",
        "ValueError",
        500,
    )


def test_a_bare_http_exception_defers_to_what_the_target_raised():
    """A stream refused before its first byte is re-raised with no cause.

    The target's exception, kept apart, is what the shadow is recorded with.
    """
    bare = HTTPException(status_code=429, detail="Too many requests")
    outcome, _ = shadow_outcome(None, raised=bare, target_error=KeyPoolExhausted("muted"))
    assert (outcome.status, outcome.error_class) == ("no_capacity", "key_pool_exhausted")
    # Without the target's exception, the status is all there is.
    outcome, _ = shadow_outcome(None, raised=bare)
    assert (outcome.status, outcome.error_class, outcome.status_code) == ("error", "http_429", 429)


def test_a_shadow_with_no_row_and_no_exception_is_an_error():
    outcome, answer = shadow_outcome(None)
    assert (outcome.status, outcome.error_class) == ("error", observe.NO_ROW)
    assert answer.text is None


def test_the_runners_end_overrides_everything():
    outcome, _ = shadow_outcome(
        _row(),
        raised=ValueError("ignored"),
        override=Failure(observe.STATUS_TIMEOUT, "timeout"),
        started_after_ms=3,
    )
    assert (outcome.status, outcome.error_class) == ("timeout", "timeout")
    # Its error is the row's, never the overridden exception's.
    assert outcome.error is None
    assert outcome.started_after_ms == 3
    outcome, _ = shadow_outcome(None, override=Failure(observe.STATUS_CANCELLED, "draining"))
    assert (outcome.status, outcome.error_class) == ("cancelled", "draining")


@pytest.mark.parametrize(
    ("exc", "status", "error_class"),
    [
        (TimeoutError(), "timeout", "timeout"),
        (asyncio.CancelledError(), "cancelled", "cancelled"),
        (UpstreamStreamIdleError(30.0), "timeout", "stream_idle"),
        (
            UpstreamRequestTimedOut(None, (), status=504, message="too long"),
            "timeout",
            "upstream_timeout",
        ),
        (RemoteMediaRefused("messages[0]"), "not_sent", "remote_media_refused"),
        # No enabled route takes the shadow's media: nothing about its target.
        (
            UnsupportedInputModalityError("no image route", modalities={"image"}),
            "not_sent",
            "unsupported_input_modality",
        ),
        (PromptNotEditable("no user message"), "not_sent", "prompt_not_editable"),
        (KeyPoolRoleRestricted("tier"), "not_sent", "key_pool_role_restricted"),
        (KeyPoolExhausted("muted"), "no_capacity", "key_pool_exhausted"),
        (KeyPoolEmpty.for_provider("zai"), "no_capacity", "key_pool_empty"),
        (UpstreamQueueWaitExpired("busy"), "no_capacity", "upstream_busy"),
        (UpstreamSaturated("full"), "no_capacity", "upstream_saturated"),
        (EngineDeclined("declined"), "no_capacity", "engine_declined"),
        (EngineWaitExpired("b:1", 2.0), "no_capacity", "engine_wait_expired"),
        (
            UpstreamModelQueued(None, (), status=503, message="model_queued"),
            "no_capacity",
            "model_queued",
        ),
        (AllCircuitsOpenError("open"), "no_capacity", "all_circuits_open"),
        (TargetUnavailableError("probe held"), "no_capacity", "target_unavailable"),
        (NimbusRoutingError("no table"), "no_capacity", "admission_unavailable"),
        (aiohttp.ClientConnectionError(), "error", "connection"),
        (aiohttp.ClientPayloadError(), "error", "client_error"),
        (ValueError("bug"), "error", "ValueError"),
    ],
)
def test_each_failure_is_classed(exc, status, error_class):
    failure = classify_failure(exc)
    assert (failure.status, failure.error_class) == (status, error_class)


@pytest.mark.parametrize(
    ("status", "code", "error_class", "verdict"),
    [
        ("ok", 200, None, False),
        ("timeout", None, "timeout", True),
        ("no_capacity", None, "upstream_busy", True),
        ("error", None, "connection", True),
        ("error", None, "client_error", True),
        ("error", 429, "http_429", True),
        ("error", 500, "http_500", True),
        ("error", 400, "http_400", None),
        ("error", 413, "http_413", None),
        # A local failure, before or without anything the target did.
        ("error", None, "ValueError", None),
        ("error", None, observe.NO_ROW, None),
        ("cancelled", None, "draining", None),
        ("not_sent", None, "key_pool_role_restricted", None),
        ("not_sent", 400, "remote_media_refused", None),
        ("not_sent", None, "unsupported_input_modality", None),
        ("not_sent", None, "prompt_not_editable", None),
    ],
)
def test_what_backs_a_target_off(status, code, error_class, verdict):
    outcome = ShadowOutcome(status=status, status_code=code, error_class=error_class)
    assert counts_against_target(outcome) is verdict


def test_a_users_request_that_raised_is_paired_with_how_it_was_answered():
    try:
        try:
            raise AllCircuitsOpenError("every route is down")
        except AllCircuitsOpenError as cause:
            raise HTTPException(status_code=503, detail="Service unavailable") from cause
    except HTTPException as exc:
        arm = raised_arm(exc, latency_ms=12)
    assert arm.status_code == 503
    assert arm.error.startswith("AllCircuitsOpenError")
    assert arm.latency_ms == 12
    bare = raised_arm(HTTPException(status_code=422, detail="bad"))
    assert bare.status_code == 422
    # Anything that is no HTTP answer was answered with a 500.
    assert raised_arm(RuntimeError("boom")).status_code == 500


def test_a_batch_item_abandoned_before_its_response_is_paired_as_cancelled():
    assert cancelled_arm(timed_out=True, latency_ms=5) == ArmOutcome(
        status_code=504,
        error="Request cancelled: the batch item's deadline passed",
        latency_ms=5,
    )
    assert cancelled_arm(timed_out=False).status_code == 499


def test_an_exception_that_cannot_describe_itself_is_named():
    exc = aiohttp.ClientResponseError(None, (), status=500, message="broken")
    assert observe.describe_error(exc) == "ClientResponseError"
