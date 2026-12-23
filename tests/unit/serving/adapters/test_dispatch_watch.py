"""What the serving layer tells a dispatch's first-token watch (``dispatch_watch``).

The reports themselves, and the adapters that make the first-output one. Each
adapter must speak up at the first frame of generated output it reads from the
upstream, before whatever it then does with that output -- a stream processor
holding an XML tool call, the Claude adapters keeping a tool call's JSON -- can
hide it from the router. The limiter's reports are pinned in
``test_upstream_limiter.py``.

The adapters also tell the handler's dispatch record what a stream cut off
before its usage would be billed on: reasoning it does not show, with the most
output the request they sent lets the upstream generate, the usage it reported
so far, and text a processor kept from the client, each before the client can
have the frame it came with. The record floors such a stream at that cap, or at
what the upstream can have generated since the attempt was sent, when less
(read here on a clock the test moves), and keeps each attempt's reports apart,
so a hedged race is billed for the leg it relays.
"""

from __future__ import annotations

import asyncio
import json
import math
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock

import pytest

from serving.adapters.anthropic import AnthropicAdapter, _opens_reasoning
from serving.adapters.base import ModelConfig
from serving.adapters.claude import ClaudeAdapter
from serving.adapters.dispatch_watch import (
    DECODE_TIME_BOUND,
    DEFAULT_HIDDEN_REASONING_RATE,
    HIDDEN_REASONING_RATE_SETTING,
    NO_FLOOR,
    OUTPUT_CAP_BOUND,
    Attempt,
    DispatchRecord,
    OutputFloor,
    attempt,
    hidden_reasoning_rate,
    report_attempt_ended,
    report_attempt_relayed,
    report_first_token,
    report_hidden_reasoning,
    report_queued,
    report_sent,
    report_usage,
    report_withheld_output,
)
from serving.adapters.openai_compat import OpenAICompatAdapter, asks_for_reasoning
from serving.config import app_config_registry as registry
from serving.http import AsyncHTTPClient
from serving.servers.sse import SSEMessage
from serving.utils import context as req_ctx

MESSAGES = [{"role": "user", "content": "weather in Paris?"}]


class _Watch:
    """Records each report, with how many upstream frames had been sent by then."""

    def __init__(self, sent: list[Any] | None = None, *, fail: bool = False) -> None:
        self.events: list[tuple[str, int]] = []
        self._sent = sent if sent is not None else []
        self._fail = fail

    def _record(self, event: str) -> None:
        self.events.append((event, len(self._sent)))
        if self._fail:
            raise RuntimeError("broken watch")

    def on_queued(self) -> None:
        self._record("queued")

    def on_sent(self) -> None:
        self._record("sent")

    def on_first_token(self) -> None:
        self._record("first_token")

    def first_tokens(self) -> list[int]:
        """Upstream frames sent when each first-output report arrived."""
        return [frames for event, frames in self.events if event == "first_token"]


@contextmanager
def _watched(watch: Any):
    with req_ctx.push(**{req_ctx.UPSTREAM_DISPATCH_WATCH: watch}):
        yield


# ------------------------------------------------------------------ reports


def test_a_broken_watch_is_logged_not_raised(caplog):
    watch = _Watch(fail=True)

    with _watched(watch), caplog.at_level("ERROR", logger="serving.adapters.dispatch_watch"):
        report_first_token()

    failures = [r for r in caplog.records if r.getMessage() == "upstream_dispatch_watch_failed"]
    assert [record.hook for record in failures] == ["on_first_token"]


# ------------------------------------------------------- the dispatch record


def _recorded(record: DispatchRecord):
    return req_ctx.push(**{req_ctx.UPSTREAM_DISPATCH_RECORD: record})


def test_a_record_is_sent_once_the_limiter_gives_the_request_its_slot():
    """It carries the route the router was dispatching to, so a cut-off call can be priced."""
    record = DispatchRecord()

    with _recorded(record):
        report_queued()
        assert not record.sent
        with req_ctx.push(provider="zai"):
            report_sent()

    assert record.sent
    assert record.provider == "zai"


async def test_a_hedged_leg_waiting_for_its_slot_leaves_the_other_on_the_wire():
    record = DispatchRecord()
    primary_sent = asyncio.Event()

    async def primary() -> None:
        report_sent()
        primary_sent.set()

    async def backup() -> None:
        await primary_sent.wait()
        report_queued()

    with _recorded(record):
        await asyncio.gather(asyncio.create_task(primary()), asyncio.create_task(backup()))

    assert record.sent


class _Clock:
    """A monotonic clock that moves only when the test moves it."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


#: The rate the record's time bound is read at here, in tokens a second.
RATE = 1000.0
#: Long enough for any cap here to be reached at RATE.
AN_HOUR = 3600.0


@pytest.mark.parametrize(
    ("seconds", "floor"),
    [
        (0.0, NO_FLOOR),
        (0.0001, OutputFloor(1, DECODE_TIME_BOUND)),
        (1.5, OutputFloor(1_500, DECODE_TIME_BOUND)),
        (1.2345, OutputFloor(1_235, DECODE_TIME_BOUND)),
        (4.2, OutputFloor(4096, OUTPUT_CAP_BOUND)),
        (AN_HOUR, OutputFloor(4096, OUTPUT_CAP_BOUND)),
    ],
    ids=["no-time", "a-moment", "seconds", "rounded-up", "past-the-cap", "an-hour"],
)
def test_the_floor_is_what_the_attempt_can_have_generated_since_it_was_sent(seconds, floor):
    """The rate times the seconds it ran, rounded up, and never more than its cap."""
    clock = _Clock()
    record = DispatchRecord(clock=clock)

    with _recorded(record):
        report_sent()
        report_hidden_reasoning(4096)

    clock.now += seconds
    assert record.output_floor(RATE) == floor


def test_the_time_before_the_request_was_sent_is_not_counted():
    """Waiting for a slot, or fetching the media the request carries, generates nothing."""
    clock = _Clock()
    record = DispatchRecord(clock=clock)

    with _recorded(record):
        report_queued()
        clock.now += 30.0
        report_sent()
        report_hidden_reasoning(64_000)

    clock.now += 2.0
    assert record.output_floor(RATE) == OutputFloor(2_000, DECODE_TIME_BOUND)


@pytest.mark.parametrize("rate", [0, -1.0, math.nan, math.inf, True])
def test_without_a_usable_rate_the_floor_is_the_cap(rate):
    clock = _Clock()
    record = DispatchRecord(clock=clock)

    with _recorded(record):
        report_sent()
        report_hidden_reasoning(4096)

    clock.now += 1.0
    assert record.output_floor(rate) == OutputFloor(4096, OUTPUT_CAP_BOUND)


def test_a_fallback_forgets_what_the_attempt_before_it_reported():
    """A key rotation or another route after a refused attempt answers afresh."""
    clock = _Clock()
    record = DispatchRecord(clock=clock)

    with _recorded(record):
        report_sent()
        report_hidden_reasoning(64_000)
        report_usage({"prompt_tokens": 900, "completion_tokens": 5})
        report_withheld_output("Let me think.")
        report_queued()
        report_sent()

    clock.now += AN_HOUR
    assert record.sent
    assert not record.hidden_reasoning
    assert record.output_floor(RATE) == NO_FLOOR
    assert record.reported_usage is None
    assert record.withheld_output == ""


def test_a_record_keeps_the_text_a_processor_withheld():
    """The ``<think>`` text a processor strips: billed upstream, never relayed."""
    record = DispatchRecord(clock=_Clock())

    with _recorded(record):
        report_sent()
        report_withheld_output("Let me ")
        report_withheld_output("")
        report_withheld_output("think.")

    assert record.withheld_output == "Let me think."


# A hedged race: two attempts side by side, one relayed.


async def test_an_undecided_race_is_floored_by_its_largest_leg():
    """Both legs ran and either may have reasoned up to its own cap; the record cannot tell."""
    clock = _Clock()
    record = DispatchRecord(clock=clock)
    all_sent = asyncio.Barrier(3)

    async def leg(cap: int | None) -> None:
        report_sent()
        await all_sent.wait()
        if cap is not None:
            report_hidden_reasoning(cap)
            # A later report from the same leg never lowers its own cap.
            report_hidden_reasoning(1)

    with _recorded(record):
        await asyncio.gather(
            asyncio.create_task(leg(3_000)),
            asyncio.create_task(leg(8_000)),
            asyncio.create_task(leg(None)),
        )

    clock.now += AN_HOUR
    assert record.output_floor(RATE) == OutputFloor(8_000, OUTPUT_CAP_BOUND)


async def test_a_cut_is_billed_for_the_leg_the_race_relays():
    """Not for the loser's usage, nor from the loser's send time."""
    clock = _Clock()
    record = DispatchRecord(clock=clock)
    primary, backup = Attempt("hedge-primary"), Attempt("hedge-backup")

    with _recorded(record):
        with attempt(primary):
            report_sent()
            report_usage({"prompt_tokens": 900, "completion_tokens": 0, "total_tokens": 900})
            report_withheld_output("A long thought " * 50)
        clock.now += 5.0
        with attempt(backup):
            report_sent()
            report_hidden_reasoning(64_000)
            report_withheld_output("A short thought")
        clock.now += 3.0
        # Undecided: the most either leg reported.
        assert record.reported_usage is not None
        assert record.withheld_output == "A long thought " * 50
        report_attempt_ended(primary)
        report_attempt_relayed(backup)
        # The loser unwinds: nothing it reports counts any more, the latest
        # usage included...
        with attempt(primary):
            report_usage({"prompt_tokens": 900, "completion_tokens": 7, "total_tokens": 907})
            report_hidden_reasoning(64_000)
            report_withheld_output("An afterthought " * 80)

        assert record.reported_usage is None
        assert record.withheld_output == "A short thought"
        assert record.output_floor(RATE) == OutputFloor(3_000, DECODE_TIME_BOUND)

        # ...nor were it sent again.
        with attempt(primary):
            report_queued()
            report_sent()
            report_hidden_reasoning(64_000)
        clock.now += AN_HOUR

    assert record.sent
    assert record.reported_usage is None
    assert record.output_floor(RATE) == OutputFloor(64_000, OUTPUT_CAP_BOUND)
    assert record.withheld_output == "A short thought"


async def test_the_losers_floor_is_not_billed_either():
    clock = _Clock()
    record = DispatchRecord(clock=clock)
    primary, backup = Attempt("hedge-primary"), Attempt("hedge-backup")
    winners_usage = {"prompt_tokens": 900, "completion_tokens": 12, "total_tokens": 912}

    with _recorded(record):
        with attempt(primary):
            report_sent()
            report_usage(winners_usage)
        with attempt(backup):
            report_sent()
            report_hidden_reasoning(64_000)
        report_attempt_ended(backup)
        report_attempt_relayed(primary)

    clock.now += AN_HOUR
    assert not record.hidden_reasoning
    assert record.output_floor(RATE) == NO_FLOOR
    assert record.reported_usage == winners_usage


async def test_relaying_a_leg_forgets_an_attempt_that_ran_before_the_race():
    """A fallback that ended before the race began answered nothing the client reads."""
    clock = _Clock()
    record = DispatchRecord(clock=clock)
    leg = Attempt("hedge-primary")

    with _recorded(record):
        report_sent()
        report_usage({"prompt_tokens": 900, "completion_tokens": 3})
        with attempt(leg):
            report_sent()
        report_attempt_relayed(leg)

    assert record.sent
    assert record.reported_usage is None


# The rate the time bound is read at.


def test_the_rate_is_a_registered_setting_applied_without_a_restart():
    entry = registry.static_entry(HIDDEN_REASONING_RATE_SETTING)

    assert entry is not None
    assert (entry.category, entry.type, entry.minimum) == ("routing", "int", 1)
    assert entry.default == str(DEFAULT_HIDDEN_REASONING_RATE)
    assert not entry.restart_required


@pytest.mark.parametrize("raw", ["0", "-20", "fast", "nan", "inf", ""])
def test_a_rate_that_is_not_a_positive_number_reads_as_the_default(monkeypatch, raw):
    monkeypatch.setenv(HIDDEN_REASONING_RATE_SETTING, raw)

    assert hidden_reasoning_rate() == DEFAULT_HIDDEN_REASONING_RATE


# ------------------------------------------------------ OpenAI-compatible


def _openai_compat(processor: str) -> OpenAICompatAdapter:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="glm-4.7",
            name="GLM 4.7",
            provider="local-glm",
            base_url="http://localhost:8000/v1",
            api_key="k",
            processor=processor,
        )
    )
    # Its own client: see ``test_upstream_limiter._adapter`` for why not the shared one.
    adapter.http = AsyncHTTPClient()
    return adapter


def _frame(delta: dict[str, Any], finish_reason: str | None = None) -> str:
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "glm-4.7",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload)}\n\n"


def _serve_openai(monkeypatch, adapter: OpenAICompatAdapter, frames: list[str]) -> list[str]:
    sent: list[str] = []

    async def upstream(*_args: Any, **_kwargs: Any):
        for frame in frames:
            sent.append(frame)
            yield frame

    monkeypatch.setattr(adapter.http, "stream_post", upstream)
    return sent


@pytest.mark.parametrize(
    "delta",
    [
        {"content": "hi"},
        {"reasoning_content": "Let me think."},
        {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "f", "arguments": ""}}]},
    ],
    ids=["content", "reasoning", "tool-call"],
)
async def test_openai_compat_reports_any_kind_of_output(monkeypatch, delta):
    adapter = _openai_compat("default")
    frames = [
        _frame({"role": "assistant", "content": ""}),
        _frame(delta),
        _frame({"content": "more"}),
        _frame({}, finish_reason="stop"),
        "data: [DONE]\n\n",
    ]
    watch = _Watch(_serve_openai(monkeypatch, adapter, frames))

    with _watched(watch):
        [chunk async for chunk in adapter.stream_chat_completion(MESSAGES)]

    assert watch.first_tokens() == [2]


def _reasoning_route() -> OpenAICompatAdapter:
    """A route that forwards ``reasoning_effort``, and streams no reasoning text."""
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="effort-route",
            name="Effort route",
            provider="reasoner-cloud",
            base_url="http://localhost:8000/v1",
            api_key="k",
            supported_params=["reasoning_effort"],
            reasoning_efforts=["none", "low", "high"],
        )
    )
    adapter.http = AsyncHTTPClient()
    return adapter


@pytest.mark.parametrize(
    ("params", "extra_body", "cap"),
    [
        ({"max_tokens": 1500}, {}, 1500),
        ({"max_tokens": 99_999}, {}, 4096),
        # The alias is read as max_tokens and sent as it (BaseAdapter.validate_params).
        ({"max_completion_tokens": 1}, {}, 1),
        ({"max_output_tokens": 1}, {}, 4096),
        ({}, {"max_completion_tokens": 2000}, 2000),
        ({"max_tokens": 1500}, {"max_completion_tokens": 3000}, 3000),
    ],
    ids=[
        "max-tokens",
        "clamped-to-the-route",
        "max-completion-tokens-sent-as-max-tokens",
        "max-output-tokens-never-sent",
        "route-extra-body",
        "largest-sent",
    ],
)
async def test_openai_compat_reports_the_output_cap_it_sent(monkeypatch, params, extra_body, cap):
    """Read from the body that went upstream, never from a field it did not carry."""
    adapter = _reasoning_route()
    adapter.config.extra_body = extra_body
    frames = [
        _frame({"role": "assistant", "content": ""}),
        _frame({"content": "Sunny."}),
        _frame({}, finish_reason="stop"),
        "data: [DONE]\n\n",
    ]
    payloads: list[dict[str, Any]] = []

    async def upstream(*_args: Any, **kwargs: Any):
        payloads.append(kwargs.get("json"))
        for frame in frames:
            yield frame

    monkeypatch.setattr(adapter.http, "stream_post", upstream)
    record = DispatchRecord()

    with _recorded(record):
        stream = adapter.stream_chat_completion(MESSAGES, reasoning_effort="high", **params)
        [chunk async for chunk in stream]

    assert adapter.config.max_output_length == 4096
    (payload,) = payloads
    assert payload["reasoning_effort"] == "high"
    assert "max_output_tokens" not in payload
    # Only the route's extra_body sends the alias under its own name.
    assert payload.get("max_completion_tokens") == extra_body.get("max_completion_tokens")
    assert record.output_floor(0).tokens == cap


@pytest.mark.parametrize(
    ("body", "by_default", "asks"),
    [
        ({}, False, False),
        ({}, True, True),
        ({"reasoning_effort": "high"}, False, True),
        ({"reasoning_effort": " None "}, True, False),
        ({"reasoning_effort": 3}, True, True),
        ({"reasoning": {"effort": "high", "exclude": True}}, False, True),
        ({"reasoning": {}}, False, True),
        ({"reasoning": {"enabled": False}}, True, False),
        ({"reasoning": {"effort": "none"}}, True, False),
        ({"reasoning": "high"}, False, False),
        ({"thinking": {"type": "enabled", "budget_tokens": 4000}}, False, True),
        ({"thinking": {"type": "disabled"}}, True, False),
        ({"reasoning_effort": "none", "reasoning": {"max_tokens": 2000}}, False, True),
        ({"reasoning_effort": "none", "thinking": {"type": "disabled"}}, True, False),
    ],
    ids=[
        "nothing",
        "nothing-on-a-route-that-reasons-unasked",
        "effort",
        "effort-none",
        "effort-not-a-word",
        "reasoning-excluded",
        "reasoning-empty",
        "reasoning-disabled",
        "reasoning-effort-none",
        "reasoning-not-an-object",
        "thinking-enabled",
        "thinking-disabled",
        "on-wins-over-off",
        "every-control-off",
    ],
)
def test_what_asks_an_openai_compatible_upstream_to_reason(body, by_default, asks):
    """Read from the body as sent; one that says nothing leaves it to the route's flag."""
    assert asks_for_reasoning(body, by_default=by_default) is asks


@pytest.mark.parametrize(
    ("route", "params", "hidden"),
    [
        ({"extra_body": {"reasoning": {"effort": "high", "exclude": True}}}, {}, True),
        ({"hides_reasoning": True}, {}, True),
        ({"hides_reasoning": True}, {"reasoning_effort": "none"}, False),
        ({}, {}, False),
    ],
    ids=["route-extra-body", "hides-reasoning", "turned-off-by-the-client", "neither"],
)
async def test_openai_compat_reports_reasoning_the_client_did_not_ask_for(
    monkeypatch, route, params, hidden
):
    """The route's own body, or its ``hides_reasoning``, says the upstream reasons out of sight."""
    adapter = _reasoning_route()
    for key, value in route.items():
        setattr(adapter.config, key, value)
    frames = [
        _frame({"role": "assistant", "content": ""}),
        _frame({"content": "Sunny."}),
        _frame({}, finish_reason="stop"),
        "data: [DONE]\n\n",
    ]
    _serve_openai(monkeypatch, adapter, frames)
    record = DispatchRecord()

    with _recorded(record):
        [chunk async for chunk in adapter.stream_chat_completion(MESSAGES, **params)]

    assert record.hidden_reasoning is hidden


# ------------------------------------------------------------ Claude family

# A response that opens with a tool call: both Claude adapters keep its JSON
# until the message ends, so nothing reaches the router before then.
_TOOL_CALL_EVENTS: list[dict[str, Any]] = [
    {
        "type": "message_start",
        "message": {
            "id": "msg_1",
            "model": "claude",
            "role": "assistant",
            "content": [],
            "usage": {"input_tokens": 5, "output_tokens": 0},
        },
    },
    {"type": "ping"},
    {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {}},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": '{"city": '},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": '"Paris"}'},
    },
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use"},
        "usage": {"output_tokens": 12},
    },
    {"type": "message_stop"},
]
#: ``content_block_start`` is the third event: the first one carrying output.
_FIRST_OUTPUT_EVENT = 3


def _tool_calls(chunks: list[str]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for chunk in chunks:
        text = chunk if isinstance(chunk, str) else chunk.decode()
        if not text.startswith("data: ") or text.strip() == "data: [DONE]":
            continue
        for choice in json.loads(text[len("data: ") :]).get("choices") or []:
            calls.extend((choice.get("delta") or {}).get("tool_calls") or [])
    return calls


async def test_claude_reports_a_tool_call_it_holds_back():
    adapter = ClaudeAdapter(
        ModelConfig(
            id="claude-sonnet-4-6",
            name="Claude Sonnet 4.6",
            provider="claude",
            base_url="https://vertex.example.com",
            api_key="test-api-key",
            supports_tools=True,
        )
    )
    adapter.http = MagicMock()
    sent: list[str] = []

    async def upstream(*_args: Any, **_kwargs: Any):
        for event in _TOOL_CALL_EVENTS:
            line = json.dumps(event)
            sent.append(line)
            yield line

    adapter.http.stream_post = upstream
    watch = _Watch(sent)

    with _watched(watch):
        stream = adapter.stream_chat_completion(MESSAGES)
        chunks = [await stream.__anext__()]
        frames_at_first_chunk = len(sent)
        chunks += [chunk async for chunk in stream]

    assert frames_at_first_chunk == len(_TOOL_CALL_EVENTS)
    assert [call["function"]["name"] for call in _tool_calls(chunks)] == ["get_weather"]
    assert watch.first_tokens() == [_FIRST_OUTPUT_EVENT]


def _serve_anthropic(
    monkeypatch, events: list[dict[str, Any]], sent: list[dict[str, Any]] | None = None
) -> AnthropicAdapter:
    """The Anthropic API adapter, answering with *events*; each body sent goes to *sent*."""

    class _Content:
        async def iter_any(self):
            for event in events:
                yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()

    class _Response:
        status = 200
        headers: dict = {"Content-Type": "text/event-stream"}  # noqa: RUF012
        content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc: Any):
            return None

    class _Session:
        def post(self, *_args: Any, **kwargs: Any):
            if sent is not None:
                sent.append(kwargs.get("json"))
            return _Response()

    async def fake_ensure_session(_self):
        return _Session()

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure_session)
    return AnthropicAdapter(
        ModelConfig(
            id="anthropic-route",
            name="Anthropic route",
            provider="anthropic",
            base_url="https://api.anthropic.com",
            provider_model_id="upstream-model",
            api_keys=["sk-ant-test"],
            supports_tools=True,
        )
    )


def _serve_vertex_claude(
    _monkeypatch, events: list[dict[str, Any]], sent: list[dict[str, Any]] | None = None
) -> ClaudeAdapter:
    """The Vertex AI Claude adapter, answering with *events*; each body sent goes to *sent*."""
    adapter = ClaudeAdapter(
        ModelConfig(
            id="vertex-route",
            name="Vertex route",
            provider="claude",
            base_url="https://vertex.example.com",
            api_key="test-api-key",
            supports_tools=True,
        )
    )
    adapter.http = MagicMock()

    async def upstream(*_args: Any, **kwargs: Any):
        if sent is not None:
            sent.append(kwargs.get("json"))
        for event in events:
            yield json.dumps(event)

    adapter.http.stream_post = upstream
    return adapter


def _thought_then_answer(block: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        _TOOL_CALL_EVENTS[0],
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "Sunny."},
        },
        {"type": "content_block_stop", "index": 1},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 900},
        },
        {"type": "message_stop"},
    ]


_CLAUDE_ADAPTERS = pytest.mark.parametrize(
    "serve", [_serve_anthropic, _serve_vertex_claude], ids=["anthropic", "vertex"]
)
THINKING = {"type": "thinking", "thinking": "", "signature": ""}


@_CLAUDE_ADAPTERS
@pytest.mark.parametrize(
    ("params", "cap"),
    [
        ({}, 4096),
        ({"max_tokens": 1500}, 1500),
        ({"max_tokens": 10**6}, 4096),
        # The alias is read as max_tokens, the smaller of the two winning.
        ({"max_tokens": 1500, "max_completion_tokens": 1}, 1),
        ({"max_output_tokens": 1}, 4096),
    ],
    ids=[
        "route-limit",
        "max-tokens",
        "clamped",
        "max-completion-tokens-smaller",
        "max-output-tokens",
    ],
)
async def test_claude_reports_the_max_tokens_it_sent_with_the_thinking(
    monkeypatch, serve, params, cap
):
    """Its chat path always sends max_tokens: the client's, clamped, or the route's limit."""
    sent: list[dict[str, Any]] = []
    adapter = serve(monkeypatch, _thought_then_answer(THINKING), sent)
    record = DispatchRecord()

    with _recorded(record):
        [chunk async for chunk in adapter.stream_chat_completion(MESSAGES, **params)]

    assert adapter.config.max_output_length == 4096
    (body,) = sent
    assert body["max_tokens"] == cap
    assert record.output_floor(0).tokens == cap


@_CLAUDE_ADAPTERS
async def test_claude_reports_no_thinking_for_an_answer_without_it(monkeypatch, serve):
    adapter = serve(monkeypatch, _TOOL_CALL_EVENTS)
    record = DispatchRecord()

    with _recorded(record):
        [chunk async for chunk in adapter.stream_chat_completion(MESSAGES)]

    assert not record.hidden_reasoning


def _messages_request(**fields: Any) -> dict[str, Any]:
    return {"model": "anthropic-route", "messages": MESSAGES, "stream": True, **fields}


@pytest.mark.parametrize(
    "block",
    [THINKING, {"type": "redacted_thinking", "data": "EmwKAhgBEgy3va3pzix"}],
    ids=["thinking", "redacted"],
)
@pytest.mark.parametrize(
    ("fields", "cap"),
    [
        ({"max_tokens": 64_000}, 64_000),
        ({"max_tokens": 700}, 700),
        ({}, 4096),
    ],
    ids=["beyond-the-route-limit", "small", "none-sent"],
)
async def test_the_passthrough_reports_the_max_tokens_it_forwarded(monkeypatch, block, fields, cap):
    """Forwarded unclamped, so the upstream may think up to the client's own max_tokens.

    Reported at the block's start, before the client can have that frame.
    """
    sent: list[dict[str, Any]] = []
    adapter = _serve_anthropic(monkeypatch, _thought_then_answer(block), sent)
    record = DispatchRecord()
    cap_at_thinking = None

    with _recorded(record):
        async for frame in adapter.stream_messages(
            _messages_request(**fields), request_id="req-1", usage_sink={}
        ):
            if cap_at_thinking is None and b'"content_block_start"' in frame:
                cap_at_thinking = record.output_floor(0).tokens

    (body,) = sent
    assert body.get("max_tokens") == fields.get("max_tokens")
    assert cap_at_thinking == cap
    assert record.output_floor(0).tokens == cap


def _sse(data: str, event: str | None = None) -> SSEMessage:
    return SSEMessage(data=data, event=event)


def _start(block: dict[str, Any]) -> str:
    return json.dumps({"type": "content_block_start", "index": 0, "content_block": block})


@pytest.mark.parametrize(
    ("message", "opens"),
    [
        (_sse(_start(THINKING), "content_block_start"), True),
        (_sse(_start({"type": "redacted_thinking", "data": "x"}), "content_block_start"), True),
        (_sse(_start(THINKING)), True),
        (_sse("\n".join(["{not json", _start(THINKING)])), True),
        (_sse(_start({"type": "text", "text": ""}), "content_block_start"), False),
        (_sse(_start({"type": "tool_use", "id": "t", "name": "f"}), "content_block_start"), False),
        (_sse(_start(THINKING), "content_block_delta"), False),
        (
            _sse(
                json.dumps(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "thinking_delta", "thinking": "content_block_start"},
                    }
                )
            ),
            False,
        ),
        (_sse('["content_block_start"]'), False),
        (_sse('{"type": "content_block_start", "content_block": "thinking"}'), False),
        (_sse("{content_block_start"), False),
    ],
    ids=[
        "thinking",
        "redacted",
        "unnamed-event",
        "after-a-bad-line",
        "text",
        "tool-use",
        "other-event-name",
        "a-delta-that-mentions-it",
        "not-an-object",
        "block-not-an-object",
        "not-json",
    ],
)
def test_what_opens_reasoning_on_the_passthrough(message, opens):
    assert _opens_reasoning(message) is opens


# ------------------------------------------------------------------- Gemini
