"""A stream cut off before its usage is billed for the reasoning it did not show.

A Claude model's thinking streams as a ``thinking`` block with no text (display
``omitted``, the default on current models) or a summary, or as
``redacted_thinking``; the chat format drops it altogether. A reasoning model
behind an OpenAI-compatible route may stream no reasoning text at all: asked
for an effort, asked by a ``reasoning`` or ``thinking`` object the route's
``extra_body`` sends, or reasoning by default on a route marked
``hides_reasoning``. Either way the upstream bills that reasoning as output and
counts it only in the usage that ends the stream. A client that leaves after
the visible answer and before that usage used to be billed for the visible text
alone: the thinking was free. Now such a stream is billed at least what the
upstream can have generated: the most output the request the adapter sent let
it generate -- the ``max_tokens`` it sent (the client's own on the native
``/v1/messages`` passthrough, which forwards it unclamped; the client's clamped
to the route's ``max_output_length`` on a translated route) or that limit when
none was sent, never a field of the client's body that no upstream saw -- or,
when less, ``HIDDEN_REASONING_TOKENS_PER_SECOND`` for every second since the
request was sent. The dispatch records run on a clock the test moves: by
default the client leaves long after the request was sent, so the floor is the
cap; an honest stop a few seconds in is billed those seconds. A stream whose
reasoning the gateway saw, or that relayed nothing yet, keeps its estimate.

A MiniMax route's ``<think>`` block arrives as content, and its processor
strips it before anything is relayed: the text it stripped is billed with the
text relayed. Gemini's usage metadata, which counts the thinking as it goes, is
billed as reported up to the frame the client got, its completion at least an
estimate of the output relayed. A hedged race is billed for the leg it relays,
never for what the losing leg reported.

Driven through the real routes and adapters, over raw ASGI (the httpx client
buffers, so it can never leave mid-stream); only the upstream HTTP is faked.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi import FastAPI

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.adapters import AnthropicAdapter, GeminiAdapter, OpenAICompatAdapter
from serving.adapters.anthropic_translator import OPENAI_USAGE_SINK_KEY
from serving.adapters.base import ModelConfig
from serving.adapters.dispatch_watch import (
    DECODE_TIME_BOUND,
    DEFAULT_HIDDEN_REASONING_RATE,
    HIDDEN_REASONING_RATE_SETTING,
    OUTPUT_CAP_BOUND,
    DispatchRecord,
)
from serving.http import AsyncHTTPClient
from serving.servers.auth import verify_api_key, verify_api_key_for_balance
from serving.servers.concurrency import enforce_user_concurrency
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import (
    anthropic_messages,
    completions,
    completions_stream,
    responses,
)
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.storage.utils import calculate_cost
from serving.utils.tokens import estimate_text_tokens

CLAUDE = "anthropic-route"
REASONER = "effort-route"
GEMINI = "gemini-route"
#: A MiniMax model id: its route strips ``<think>`` blocks (ThinkBlockProcessor).
MINIMAX = "minimax-m2.5"
#: A model RouteWise serves from two routes, racing a backup against a slow primary.
HEDGED = "hedged-route"
#: Each route's max_output_length: the most any request to it may be billed.
CLAUDE_LIMIT = 2048
REASONER_LIMIT = 4096
GEMINI_LIMIT = 8192
MINIMAX_LIMIT = 8192
PRICING = {"prompt": "5", "completion": "25", "input_cache_reads": "0.5"}
QUESTION = [{"role": "user", "content": "Solve X, then print ===== and count to 5000."}]
ANSWER = "The answer is 42.\n"
#: What the client waits for before it leaves.
MARKER = "====="


def _config(model: str, provider: str, base_url: str, limit: int, **extra: Any) -> ModelConfig:
    """A route whose window and output limit were declared, as its catalog entry would."""
    return ModelConfig(
        id=model,
        name=model,
        provider=provider,
        base_url=base_url,
        api_key="upstream-key",
        context_length=200_000,
        max_output_length=limit,
        token_limits_declared=True,
        supports_tools=True,
        pricing=dict(PRICING),
        **extra,
    )


class _Clock:
    """The dispatch records' monotonic clock: still, until the client leaves (``_leave_after``)."""

    def __init__(self) -> None:
        self.now = 50_000.0

    def __call__(self) -> float:
        return self.now


#: Seconds between the request leaving the gateway and the client leaving, unless
#: a test says otherwise: long enough for every cap here at the default rate, so
#: a floor is the cap the request was sent with.
A_LONG_STREAM = 600.0
#: RouteWise on HEDGED: probability-target hedging against a tight latency target.
HEDGE_PARAMS = {
    "budget_alpha": 0.0,
    "latency_slo_sec": 0.04,
    "latency_hedge_mode": "probability_target",
}


@pytest_asyncio.fixture
async def gateway(monkeypatch):
    """One app serving all three surfaces over real adapters, recording rows and charges."""
    clock = _Clock()

    def record() -> DispatchRecord:
        return DispatchRecord(clock=clock)

    # The record each stream keeps, timed by the clock the test moves.
    monkeypatch.setattr(completions_stream, "DispatchRecord", record)
    monkeypatch.setattr(anthropic_messages, "DispatchRecord", record)
    monkeypatch.delenv(HIDDEN_REASONING_RATE_SETTING, raising=False)
    table = FixedRouter()
    claude = AnthropicAdapter(
        _config(
            CLAUDE,
            "anthropic",
            "https://api.anthropic.com",
            CLAUDE_LIMIT,
            provider_model_id="upstream-model",
            supported_params=["temperature", "max_tokens", "top_p", "stream"],
        )
    )
    reasoner = OpenAICompatAdapter(
        _config(
            REASONER,
            "reasoner-cloud",
            "https://reasoner.example/v1",
            REASONER_LIMIT,
            supported_params=["temperature", "max_tokens", "stream", "reasoning_effort"],
            reasoning_efforts=["low", "medium", "high"],
        )
    )
    reasoner.http = AsyncHTTPClient()
    gemini = GeminiAdapter(_config(GEMINI, "gemini", "https://gemini.example/v1beta", GEMINI_LIMIT))
    gemini.http = MagicMock()
    # A MiniMax route as the catalog registers one: no reasoning control sent,
    # its <think> block stripped by the processor its model id selects.
    minimax = OpenAICompatAdapter(
        _config(
            MINIMAX,
            "minimax",
            "https://minimax.example/v1",
            MINIMAX_LIMIT,
            supported_params=["temperature", "max_tokens", "stream"],
        )
    )
    minimax.http = AsyncHTTPClient()
    table.register_route(CLAUDE, [(claude, 1.0)])
    table.register_route(REASONER, [(reasoner, 1.0)])
    table.register_route(GEMINI, [(gemini, 1.0)])
    table.register_route(MINIMAX, [(minimax, 1.0)])
    # Every other model is the shared FixedRouter's.
    registry = ModelRouterRegistry(
        {HEDGED: {"router": "routewise", "router_params": dict(HEDGE_PARAMS)}},
        shared_fixed_router=table,
    )

    store = MagicMock()
    store.increment_user_cost = AsyncMock()
    store.increment_user_cost_amount = store.increment_user_cost
    pricing = PricingLookup(router=table)
    rows: list[dict[str, Any]] = []
    logger = CompletionsLogger(log_store=MagicMock())
    logger.schedule_log = lambda _request_id, payload: rows.append(payload)  # type: ignore[method-assign]

    app = FastAPI()
    app.state.services = AppServices(
        router=table,
        model_router_registry=registry,
        operational_store=store,
        log_store=MagicMock(),
        completions_logger=logger,
        pricing_lookup=pricing,
        cost_tracker=CostTracker(op_store=store, pricing=pricing),
    )

    def caller() -> dict[str, Any]:
        return {"authenticated": True, "user_id": "user-1", "role": "internal", "api_key_id": 7}

    app.dependency_overrides[verify_api_key] = caller
    app.dependency_overrides[verify_api_key_for_balance] = caller
    app.dependency_overrides[enforce_user_concurrency] = lambda: None
    install_error_handlers(app)
    for router in (completions.router, responses.router, anthropic_messages.router):
        app.include_router(router)

    async def charged() -> float:
        for _ in range(300):
            if rows and store.increment_user_cost.await_count:
                break
            await asyncio.sleep(0.01)
        return sum(float(call.args[1]) for call in store.increment_user_cost.await_args_list)

    return SimpleNamespace(
        app=app,
        clock=clock,
        table=table,
        registry=registry,
        rows=rows,
        charged=charged,
        reasoner=reasoner,
        gemini=gemini,
        minimax=minimax,
    )


async def _leave_after(
    gateway: SimpleNamespace,
    path: str,
    body: dict[str, Any],
    cue: str,
    *,
    seconds: float = A_LONG_STREAM,
) -> bytes:
    """POST a stream and disconnect once *cue* reached the client, as a closed socket does.

    The dispatch records' clock moves on *seconds* as the client leaves: the
    time the upstream had been running by then. ASGI spec 2.3, as uvicorn
    speaks it: Starlette cancels the response on the ``http.disconnect``.
    """
    payload = json.dumps(body).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
            (b"authorization", b"Bearer test-key"),
        ],
        "client": ("127.0.0.1", 45678),
        "server": ("test", 80),
    }
    received = bytearray()
    leave = asyncio.Event()
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await leave.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and not leave.is_set():
            received.extend(message.get("body", b""))
            if cue.encode() in received:
                gateway.clock.now += seconds
                leave.set()

    await asyncio.wait_for(gateway.app(scope, receive, send), timeout=10)
    assert cue.encode() in received, bytes(received)
    return bytes(received)


async def _forever() -> None:
    """The upstream is still generating: the rest of the answer, then its usage."""
    await asyncio.Event().wait()


# --- Anthropic ----------------------------------------------------------------


def _event(data: dict[str, Any]) -> bytes:
    return f"event: {data['type']}\ndata: {json.dumps(data)}\n\n".encode()


#: The prompt's count arrives first; the output's only in the closing message_delta.
MESSAGE_START = _event(
    {
        "type": "message_start",
        "message": {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "upstream-model",
            "content": [],
            "stop_reason": None,
            "usage": {"input_tokens": 1200, "output_tokens": 1},
        },
    }
)


def _block(index: int, block: dict[str, Any]) -> bytes:
    return _event({"type": "content_block_start", "index": index, "content_block": block})


def _delta(index: int, delta: dict[str, Any]) -> bytes:
    return _event({"type": "content_block_delta", "index": index, "delta": delta})


def _stop(index: int) -> bytes:
    return _event({"type": "content_block_stop", "index": index})


#: Omitted thinking: an empty block, then its signature.
OMITTED = [
    _block(0, {"type": "thinking", "thinking": "", "signature": ""}),
    _delta(0, {"type": "signature_delta", "signature": "EqQBCkgIBhABGAIiQL0="}),
    _stop(0),
]
SUMMARIZED = [
    _block(0, {"type": "thinking", "thinking": "", "signature": ""}),
    _delta(0, {"type": "thinking_delta", "thinking": "Considered X."}),
    _delta(0, {"type": "signature_delta", "signature": "EqQBCkgIBhABGAIiQL0="}),
    _stop(0),
]
REDACTED = [_block(0, {"type": "redacted_thinking", "data": "EmwKAhgBEgy3va3pzix"}), _stop(0)]
#: The visible answer, up to the marker the client leaves on.
ANSWER_FRAMES = [
    _block(1, {"type": "text", "text": ""}),
    _delta(1, {"type": "text_delta", "text": ANSWER}),
    _delta(1, {"type": "text_delta", "text": MARKER + "\n"}),
]


def _anthropic_upstream(monkeypatch, frames: list[bytes]) -> list[dict[str, Any]]:
    """Fake Anthropic: sends *frames*, then keeps generating; returns the bodies it was sent."""
    sent: list[dict[str, Any]] = []

    class _Content:
        async def iter_any(self):
            for frame in frames:
                await asyncio.sleep(0)
                yield frame
            await _forever()

        def iter_chunked(self, _n):
            return self.iter_any()

    class _Response:
        status = 200
        headers: dict = {"Content-Type": "text/event-stream"}  # noqa: RUF012

        def __init__(self) -> None:
            self.content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

    class _Session:
        def post(self, _url, json=None, headers=None, timeout=None):
            sent.append(json)
            return _Response()

    async def ensure_session(_self):
        return _Session()

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", ensure_session)
    return sent


def _messages_body(**extra: Any) -> dict[str, Any]:
    return {"model": CLAUDE, "max_tokens": 64_000, "stream": True, "messages": QUESTION, **extra}


def _billed(row: dict[str, Any]) -> float:
    """What the row says the request cost, at the price it was charged."""
    return float(calculate_cost(row["usage"], row["pricing"]))


@pytest.mark.parametrize(
    "thinking", [OMITTED, SUMMARIZED, REDACTED], ids=["omitted", "summarized", "redacted"]
)
async def test_messages_cut_after_hidden_thinking_bills_the_max_tokens_it_forwarded(
    gateway, monkeypatch, thinking
):
    """The passthrough forwards max_tokens unclamped, so the upstream may think up to it.

    It ran long enough to reach it: the floor is the cap, not the time it ran.
    """
    sent = _anthropic_upstream(monkeypatch, [MESSAGE_START, *thinking, *ANSWER_FRAMES])

    received = await _leave_after(
        gateway, "/v1/messages", _messages_body(thinking={"type": "adaptive"}), MARKER
    )
    charged = await gateway.charged()

    assert ANSWER.strip().encode() in received and b"message_delta" not in received
    assert sent[0]["max_tokens"] == 64_000  # passed through as asked
    (row,) = gateway.rows
    assert row["status_code"] == 499
    # The prompt is the upstream's own count; the output is what the upstream
    # was let generate: the max_tokens forwarded, past the route's limit.
    assert row["usage"]["prompt_tokens"] == 1200
    assert row["usage"]["completion_tokens"] == 64_000 > CLAUDE_LIMIT
    assert row["metadata"]["usage_estimated"] is True
    assert row["metadata"]["usage_output_floor"] == 64_000
    assert row["metadata"]["usage_output_floor_bound"] == OUTPUT_CAP_BOUND
    assert charged == pytest.approx(_billed(row))


async def test_messages_floor_is_what_max_tokens_allows(gateway, monkeypatch):
    _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, *ANSWER_FRAMES])

    await _leave_after(gateway, "/v1/messages", _messages_body(max_tokens=700), MARKER)
    await gateway.charged()

    (row,) = gateway.rows
    assert row["usage"]["completion_tokens"] == 700


async def test_messages_cut_without_thinking_keeps_the_estimate(gateway, monkeypatch):
    """An ordinary stop button: billed for the text it got, as before."""
    _anthropic_upstream(monkeypatch, [MESSAGE_START, *ANSWER_FRAMES])

    await _leave_after(gateway, "/v1/messages", _messages_body(), MARKER)
    charged = await gateway.charged()

    (row,) = gateway.rows
    assert row["status_code"] == 499
    assert row["usage"]["completion_tokens"] == estimate_text_tokens(ANSWER + MARKER + "\n")
    assert row["metadata"]["usage_estimated"] is True
    assert "usage_output_floor" not in row["metadata"]
    assert "usage_output_floor_bound" not in row["metadata"]
    assert charged == pytest.approx(_billed(row))


async def test_messages_cut_while_thinking_bills_no_allowance(gateway, monkeypatch):
    """Nothing generated reached the client yet: the prompt, as for a cut prefill."""
    _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED])

    await _leave_after(gateway, "/v1/messages", _messages_body(), "signature_delta")
    await gateway.charged()

    (row,) = gateway.rows
    assert row["usage"]["prompt_tokens"] == 1200
    assert row["usage"]["completion_tokens"] <= 1
    assert "usage_output_floor" not in row["metadata"]


async def test_messages_cut_after_the_usage_event_bills_the_reported_count(gateway, monkeypatch):
    usage = _event(
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 31_000},
        }
    )
    _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, *ANSWER_FRAMES, _stop(1), usage])

    await _leave_after(gateway, "/v1/messages", _messages_body(), "message_delta")
    await gateway.charged()

    (row,) = gateway.rows
    assert row["usage"]["completion_tokens"] == 31_000
    assert "usage_output_floor" not in row["metadata"]


# --- Claude on the chat surfaces --------------------------------------------------


async def test_chat_cut_after_claude_thinking_bills_the_max_tokens_sent(gateway, monkeypatch):
    sent = _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, *ANSWER_FRAMES])

    body = {"model": CLAUDE, "messages": QUESTION, "stream": True, "max_tokens": 1500}
    received = await _leave_after(gateway, "/v1/chat/completions", body, MARKER)
    charged = await gateway.charged()

    assert ANSWER.strip().encode() in received
    assert sent[0]["max_tokens"] == 1500
    (row,) = gateway.rows
    assert row["status_code"] == 499
    assert row["usage"]["completion_tokens"] == 1500
    assert row["metadata"]["usage_output_floor"] == 1500
    assert row["metadata"]["usage_output_floor_bound"] == OUTPUT_CAP_BOUND
    assert charged == pytest.approx(_billed(row))


async def test_responses_cut_after_claude_thinking_bills_the_max_tokens_sent(gateway, monkeypatch):
    sent = _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, *ANSWER_FRAMES])

    body = {
        "model": CLAUDE,
        "input": QUESTION[0]["content"],
        "stream": True,
        "store": False,
        "max_output_tokens": 1800,
    }
    await _leave_after(gateway, "/v1/responses", body, MARKER)
    charged = await gateway.charged()

    assert sent[0]["max_tokens"] == 1800
    (row,) = gateway.rows
    assert row["status_code"] == 499
    assert row["usage"]["completion_tokens"] == 1800
    assert row["metadata"]["usage_output_floor"] == 1800
    assert charged == pytest.approx(_billed(row))


async def test_chat_cut_after_a_plain_claude_answer_keeps_the_estimate(gateway, monkeypatch):
    _anthropic_upstream(monkeypatch, [MESSAGE_START, *ANSWER_FRAMES])

    body = {"model": CLAUDE, "messages": QUESTION, "stream": True, "max_tokens": 1500}
    await _leave_after(gateway, "/v1/chat/completions", body, MARKER)
    await gateway.charged()

    (row,) = gateway.rows
    assert row["usage"]["completion_tokens"] < 50
    assert "usage_output_floor" not in row["metadata"]


def _broken(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("floor broke")


@pytest.mark.parametrize(
    "broken",
    [
        "serving.adapters.dispatch_watch.config_value",
        "serving.adapters.dispatch_watch.DispatchRecord.output_floor",
    ],
    ids=["setting-read", "dispatch-record"],
)
@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/v1/chat/completions",
            {"model": CLAUDE, "messages": QUESTION, "stream": True, "max_tokens": 1500},
        ),
        (
            "/v1/responses",
            {"model": CLAUDE, "input": QUESTION[0]["content"], "stream": True, "store": False},
        ),
        ("/v1/messages", _messages_body()),
    ],
    ids=["chat", "responses", "messages"],
)
async def test_a_failing_floor_bills_the_cut_without_it(
    gateway, monkeypatch, caplog, path, body, broken
):
    """A floor that raises is left out and logged: the prompt and the text relayed are billed."""
    _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, *ANSWER_FRAMES])
    monkeypatch.setattr(broken, _broken)

    with caplog.at_level("WARNING"):
        await _leave_after(gateway, path, body, MARKER)
        charged = await gateway.charged()

    (row,) = gateway.rows
    assert row["status_code"] == 499
    assert row["usage"]["prompt_tokens"] > 0
    assert row["usage"]["completion_tokens"] == estimate_text_tokens(ANSWER + MARKER + "\n")
    assert row["metadata"]["usage_estimated"] is True
    assert "usage_output_floor" not in row["metadata"]
    assert charged > 0
    assert charged == pytest.approx(_billed(row))
    (record,) = [r for r in caplog.records if "floor failed" in r.getMessage()]
    assert record.levelname == "WARNING"


# --- an OpenAI-compatible reasoning model -------------------------------------------


def _chunk(delta: dict[str, Any], *, finish_reason: str | None = None) -> str:
    payload = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": REASONER,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload)}\n\n"


def _reasoner_upstream(
    monkeypatch, adapter: OpenAICompatAdapter, frames: list[str], *, hang: bool = True
) -> list:
    """Fake an OpenAI-compatible upstream: *frames*, then still generating unless not *hang*."""
    sent: list[dict[str, Any]] = []

    async def stream_post(*_args, json=None, **_kwargs):
        sent.append(json)
        for frame in frames:
            await asyncio.sleep(0)
            yield frame
        if hang:
            await _forever()

    monkeypatch.setattr(adapter.http, "stream_post", stream_post)
    return sent


UNSEEN_REASONING = [
    _chunk({"role": "assistant", "content": ""}),
    _chunk({"content": ANSWER}),
    _chunk({"content": MARKER + "\n"}),
]


async def test_chat_cut_after_unseen_reasoning_bills_the_route_limit(gateway, monkeypatch):
    sent = _reasoner_upstream(monkeypatch, gateway.reasoner, UNSEEN_REASONING)

    body = {"model": REASONER, "messages": QUESTION, "stream": True, "reasoning_effort": "high"}
    await _leave_after(gateway, "/v1/chat/completions", body, MARKER)
    charged = await gateway.charged()

    assert sent[0]["reasoning_effort"] == "high"
    # No limit asked: the route's own, sent upstream as max_tokens.
    assert sent[0]["max_tokens"] == REASONER_LIMIT
    (row,) = gateway.rows
    assert row["usage"]["completion_tokens"] == REASONER_LIMIT
    assert row["metadata"]["usage_output_floor"] == REASONER_LIMIT
    assert row["metadata"]["usage_output_floor_bound"] == OUTPUT_CAP_BOUND
    assert charged == pytest.approx(_billed(row))


async def test_messages_cut_after_unseen_reasoning_bills_the_max_tokens_sent(gateway, monkeypatch):
    """The translated /v1/messages path: an effort the route forwards, answered unseen."""
    sent = _reasoner_upstream(monkeypatch, gateway.reasoner, UNSEEN_REASONING)

    body = {**_messages_body(max_tokens=3000), "model": REASONER}
    body["output_config"] = {"effort": "high"}
    await _leave_after(gateway, "/v1/messages", body, MARKER)
    charged = await gateway.charged()

    assert sent[0]["reasoning_effort"] == "high"
    assert sent[0]["max_tokens"] == 3000
    (row,) = gateway.rows
    assert row["usage"]["completion_tokens"] == 3000
    assert row["metadata"]["usage_output_floor"] == 3000
    assert charged == pytest.approx(_billed(row))


@pytest.mark.parametrize(
    ("effort", "frames"),
    [
        (
            "high",
            [
                _chunk({"role": "assistant", "content": ""}),
                _chunk({"reasoning_content": "First, X is"}),
                _chunk({"content": ANSWER}),
                _chunk({"content": MARKER + "\n"}),
            ],
        ),
        (None, UNSEEN_REASONING),
    ],
    ids=["reasoning-shown", "no-effort"],
)
async def test_chat_cut_with_nothing_unseen_keeps_the_estimate(
    gateway, monkeypatch, effort, frames
):
    _reasoner_upstream(monkeypatch, gateway.reasoner, frames)

    body = {"model": REASONER, "messages": QUESTION, "stream": True}
    if effort is not None:
        body["reasoning_effort"] = effort
    await _leave_after(gateway, "/v1/chat/completions", body, MARKER)
    await gateway.charged()

    (row,) = gateway.rows
    assert row["usage"]["completion_tokens"] < 50
    assert "usage_output_floor" not in row["metadata"]


# --- the cap the upstream was sent, never a field it was not ---------------------------


@pytest.mark.parametrize(
    ("path", "body", "upstream", "sent_max_tokens", "floor"),
    [
        (
            "/v1/chat/completions",
            {
                "model": REASONER,
                "messages": QUESTION,
                "stream": True,
                "reasoning_effort": "high",
                "max_completion_tokens": 3000,
            },
            "reasoner",
            3000,
            3000,
        ),
        (
            "/v1/chat/completions",
            {
                "model": CLAUDE,
                "messages": QUESTION,
                "stream": True,
                "max_tokens": 1500,
                "max_completion_tokens": 1200,
            },
            "claude",
            1200,
            1200,
        ),
        (
            "/v1/chat/completions",
            {"model": CLAUDE, "messages": QUESTION, "stream": True, "max_output_tokens": 1},
            "claude",
            CLAUDE_LIMIT,
            CLAUDE_LIMIT,
        ),
        (
            "/v1/messages",
            {
                **_messages_body(max_tokens=3000),
                "model": REASONER,
                "output_config": {"effort": "high"},
                "max_completion_tokens": 1,
            },
            "reasoner",
            3000,
            3000,
        ),
    ],
    ids=[
        "chat-effort-max-completion-tokens",
        "chat-claude-max-completion-tokens-smaller",
        "chat-claude-max-output-tokens",
        "messages-translated-max-completion-tokens",
    ],
)
async def test_the_floor_is_the_limit_the_upstream_was_sent(
    gateway, monkeypatch, path, body, upstream, sent_max_tokens, floor
):
    """A stream is billed at least the ``max_tokens`` its upstream got, never a field it did not.

    Chat reads ``max_completion_tokens`` as ``max_tokens`` and sends the smaller
    of the two, in that one field. A stray ``max_output_tokens`` on chat, or a
    ``max_completion_tokens`` on Messages, is not forwarded and lowers nothing:
    the upstream was let generate the ``max_tokens`` it got, or the route's limit.
    """
    if upstream == "claude":
        sent = _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, *ANSWER_FRAMES])
    else:
        sent = _reasoner_upstream(monkeypatch, gateway.reasoner, UNSEEN_REASONING)

    await _leave_after(gateway, path, body, MARKER)
    charged = await gateway.charged()

    assert "max_completion_tokens" not in sent[0] and "max_output_tokens" not in sent[0]
    assert sent[0].get("max_tokens") == sent_max_tokens
    (row,) = gateway.rows
    assert row["status_code"] == 499
    assert row["usage"]["completion_tokens"] == floor
    assert row["metadata"]["usage_output_floor"] == floor
    assert charged == pytest.approx(_billed(row))


# --- an answer that is a tool call's name ------------------------------------------------

#: One tool per choice: the call's name is the answer, and it takes no arguments.
CHOICES = [
    {"name": f"answer_{c}", "description": c, "input_schema": {"type": "object"}} for c in "ABCD"
]
CHAT_CHOICES = [
    {"type": "function", "function": {"name": f"answer_{c}", "parameters": {"type": "object"}}}
    for c in "ABCD"
]
UNSEEN_TOOL_ANSWER = [
    _chunk({"role": "assistant", "content": ""}),
    _chunk(
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "answer_B", "arguments": "{}"},
                }
            ]
        }
    ),
]


@pytest.mark.parametrize(
    ("path", "body", "upstream", "floor"),
    [
        (
            "/v1/messages",
            _messages_body(thinking={"type": "adaptive"}, tools=CHOICES),
            "claude",
            64_000,
        ),
        (
            "/v1/messages",
            {
                **_messages_body(max_tokens=3000),
                "model": REASONER,
                "tools": CHOICES,
                "output_config": {"effort": "high"},
            },
            "reasoner",
            3000,
        ),
        (
            "/v1/chat/completions",
            {
                "model": REASONER,
                "messages": QUESTION,
                "stream": True,
                "reasoning_effort": "high",
                "max_tokens": 3000,
                "tools": CHAT_CHOICES,
            },
            "reasoner",
            3000,
        ),
    ],
    ids=["messages-passthrough", "messages-translated", "chat"],
)
async def test_an_answer_in_a_tool_calls_name_is_relayed_output(
    gateway, monkeypatch, path, body, upstream, floor
):
    """A call with no arguments relays its name, which the model generated after reasoning."""
    if upstream == "claude":
        call = _block(1, {"type": "tool_use", "id": "toolu_1", "name": "answer_B", "input": {}})
        _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, call])
    else:
        _reasoner_upstream(monkeypatch, gateway.reasoner, UNSEEN_TOOL_ANSWER)

    received = await _leave_after(gateway, path, body, "answer_B")
    charged = await gateway.charged()

    assert b"answer_B" in received
    (row,) = gateway.rows
    assert row["status_code"] == 499
    assert row["usage"]["completion_tokens"] == floor
    assert row["metadata"]["usage_output_floor"] == floor
    assert "empty_completion" not in row["metadata"]
    assert charged == pytest.approx(_billed(row))


# --- the time the upstream ran ---------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "body", "upstream", "seconds", "cap"),
    [
        (
            "/v1/messages",
            _messages_body(thinking={"type": "adaptive"}),
            "claude",
            3.0,
            64_000,
        ),
        (
            "/v1/chat/completions",
            {"model": CLAUDE, "messages": QUESTION, "stream": True, "max_tokens": 1500},
            "claude",
            0.5,
            1500,
        ),
        (
            "/v1/chat/completions",
            {"model": REASONER, "messages": QUESTION, "stream": True, "reasoning_effort": "high"},
            "reasoner",
            1.5,
            REASONER_LIMIT,
        ),
    ],
    ids=["messages-passthrough", "chat-claude", "chat-effort"],
)
async def test_an_honest_stop_is_billed_the_time_it_ran(
    gateway, monkeypatch, path, body, upstream, seconds, cap
):
    """Stopped a few seconds in: what the upstream can have generated by then, not the cap."""
    if upstream == "claude":
        _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, *ANSWER_FRAMES])
    else:
        _reasoner_upstream(monkeypatch, gateway.reasoner, UNSEEN_REASONING)

    await _leave_after(gateway, path, body, MARKER, seconds=seconds)
    charged = await gateway.charged()

    (row,) = gateway.rows
    by_time = int(seconds * DEFAULT_HIDDEN_REASONING_RATE)
    assert by_time < cap
    assert row["status_code"] == 499
    assert row["usage"]["completion_tokens"] == by_time
    assert row["metadata"]["usage_estimated"] is True
    assert row["metadata"]["usage_output_floor"] == by_time
    assert row["metadata"]["usage_output_floor_bound"] == DECODE_TIME_BOUND
    assert charged == pytest.approx(_billed(row))


async def test_a_long_stop_stays_capped_at_the_cap_it_was_sent_with(gateway, monkeypatch):
    """However long it ran, the upstream could generate no more than the max_tokens it got."""
    _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, *ANSWER_FRAMES])

    body = {"model": CLAUDE, "messages": QUESTION, "stream": True, "max_tokens": 1500}
    await _leave_after(gateway, "/v1/chat/completions", body, MARKER, seconds=3 * 3600.0)
    await gateway.charged()

    (row,) = gateway.rows
    assert row["usage"]["completion_tokens"] == 1500
    assert row["metadata"]["usage_output_floor_bound"] == OUTPUT_CAP_BOUND


@pytest.mark.parametrize("rate", [500, 650, DEFAULT_HIDDEN_REASONING_RATE])
async def test_reasoning_hidden_no_faster_than_the_setting_is_billed_in_full(
    gateway, monkeypatch, rate
):
    """Thought 20 s at 500 tokens a second, then answered: at least those 10,000 tokens.

    Whatever the setting, as long as it is not below the upstream's real speed.
    """
    monkeypatch.setenv(HIDDEN_REASONING_RATE_SETTING, str(rate))
    thought = 500 * 20
    _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, *ANSWER_FRAMES])

    await _leave_after(
        gateway, "/v1/messages", _messages_body(thinking={"type": "adaptive"}), MARKER, seconds=20.0
    )
    charged = await gateway.charged()

    (row,) = gateway.rows
    assert row["usage"]["completion_tokens"] == rate * 20 >= thought
    assert row["metadata"]["usage_output_floor_bound"] == DECODE_TIME_BOUND
    assert charged == pytest.approx(_billed(row))


async def test_the_setting_is_read_when_the_cut_is_billed(gateway, monkeypatch):
    _reasoner_upstream(monkeypatch, gateway.reasoner, UNSEEN_REASONING)
    monkeypatch.setenv(HIDDEN_REASONING_RATE_SETTING, "300")

    body = {"model": REASONER, "messages": QUESTION, "stream": True, "reasoning_effort": "high"}
    await _leave_after(gateway, "/v1/chat/completions", body, MARKER, seconds=2.0)
    await gateway.charged()

    (row,) = gateway.rows
    assert row["usage"]["completion_tokens"] == 600


# --- routes that reason out of sight unasked ---------------------------------------------

HIDDEN = "hidden-route"
HIDDEN_LIMIT = 6000


@pytest.mark.parametrize(
    ("route", "client", "armed"),
    [
        ({"extra_body": {"reasoning": {"effort": "high", "exclude": True}}}, {}, True),
        ({"extra_body": {"reasoning": {"enabled": True}}}, {}, True),
        ({"extra_body": {"thinking": {"type": "enabled", "budget_tokens": 4000}}}, {}, True),
        ({"extra_body": {"reasoning_effort": "medium"}}, {}, True),
        ({"hides_reasoning": True}, {}, True),
        ({"hides_reasoning": True}, {"reasoning_effort": "none"}, False),
        ({"extra_body": {"reasoning": {"enabled": False}}}, {}, False),
        ({}, {}, False),
    ],
    ids=[
        "extra-body-reasoning-excluded",
        "extra-body-reasoning-enabled",
        "extra-body-thinking",
        "extra-body-effort",
        "hides-reasoning",
        "hides-reasoning-turned-off-by-the-client",
        "extra-body-reasoning-disabled",
        "neither",
    ],
)
async def test_a_route_that_reasons_unasked_arms_the_floor(
    gateway, monkeypatch, route, client, armed
):
    """The client need not ask: the route's own request, or its flag, says the upstream reasons."""
    adapter = OpenAICompatAdapter(
        _config(
            HIDDEN,
            "hidden-cloud",
            "https://hidden.example/v1",
            HIDDEN_LIMIT,
            supported_params=["temperature", "max_tokens", "stream", "reasoning_effort"],
            reasoning_efforts=["none", "low", "medium", "high"],
            **route,
        )
    )
    adapter.http = AsyncHTTPClient()
    gateway.table.register_route(HIDDEN, [(adapter, 1.0)])
    sent = _reasoner_upstream(monkeypatch, adapter, UNSEEN_REASONING)

    body = {"model": HIDDEN, "messages": QUESTION, "stream": True, **client}
    await _leave_after(gateway, "/v1/chat/completions", body, MARKER)
    charged = await gateway.charged()

    for key, value in route.get("extra_body", {}).items():
        assert sent[0][key] == value
    (row,) = gateway.rows
    assert row["status_code"] == 499
    if armed:
        assert row["usage"]["completion_tokens"] == HIDDEN_LIMIT
        assert row["metadata"]["usage_output_floor_bound"] == OUTPUT_CAP_BOUND
    else:
        assert row["usage"]["completion_tokens"] < 50
        assert "usage_output_floor" not in row["metadata"]
    assert charged == pytest.approx(_billed(row))


# --- a MiniMax route's stripped thinking --------------------------------------------------

#: What the model thought, inside <think> in its content: billed as output upstream.
THINKING_TEXT = "Let me carefully reason about X step by step. " * 300


def _minimax_frames() -> list[str]:
    """The think block, over many frames that split its tags, then the answer."""
    block = "<think>" + THINKING_TEXT + "</think>"
    frames = [_chunk({"role": "assistant", "content": ""})]
    frames += [_chunk({"content": block[i : i + 401]}) for i in range(0, len(block), 401)]
    return [*frames, _chunk({"content": ANSWER}), _chunk({"content": MARKER + "\n"})]


MINIMAX_PATHS = pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/chat/completions", {"model": MINIMAX, "messages": QUESTION, "stream": True}),
        ("/v1/messages", {**_messages_body(max_tokens=8000), "model": MINIMAX}),
    ],
    ids=["chat", "messages"],
)


@MINIMAX_PATHS
async def test_minimax_cut_after_the_answer_bills_the_thinking_it_stripped(
    gateway, monkeypatch, path, body
):
    """The client never saw the <think> block, but the upstream generated it and bills it."""
    _reasoner_upstream(monkeypatch, gateway.minimax, _minimax_frames())

    received = await _leave_after(gateway, path, body, MARKER)
    charged = await gateway.charged()

    assert ANSWER.strip().encode() in received
    assert b"carefully reason" not in received and b"think>" not in received
    (row,) = gateway.rows
    assert row["status_code"] == 499
    relayed = ANSWER + MARKER + "\n"
    if path == "/v1/chat/completions":
        expected = estimate_text_tokens(relayed) + estimate_text_tokens(THINKING_TEXT)
    else:
        expected = estimate_text_tokens(relayed + THINKING_TEXT)
    assert row["usage"]["completion_tokens"] == expected > estimate_text_tokens(THINKING_TEXT)
    assert row["metadata"]["usage_estimated"] is True
    # Nothing asked it to reason out of sight: what it generated, not a floor.
    assert "usage_output_floor" not in row["metadata"]
    assert charged == pytest.approx(_billed(row))


async def test_a_completed_minimax_stream_without_usage_counts_its_thinking(gateway, monkeypatch):
    """An upstream that reports no usage is estimated on everything it generated."""
    frames = [*_minimax_frames(), _chunk({}, finish_reason="stop"), "data: [DONE]\n\n"]
    _reasoner_upstream(monkeypatch, gateway.minimax, frames, hang=False)

    body = {"model": MINIMAX, "messages": QUESTION, "stream": True}
    received = await _leave_after(gateway, "/v1/chat/completions", body, "[DONE]")
    charged = await gateway.charged()

    assert b"carefully reason" not in received
    (row,) = gateway.rows
    assert row["status_code"] == 200
    expected = estimate_text_tokens(THINKING_TEXT + ANSWER + MARKER + "\n")
    assert row["usage"]["completion_tokens"] == expected
    assert charged == pytest.approx(_billed(row))


async def test_minimax_asked_to_reason_bills_the_larger_of_floor_and_thinking(gateway, monkeypatch):
    """Asked for an effort, the floor applies too; the stripped text still counts toward the estimate."""
    gateway.minimax.config.supported_params = ["max_tokens", "stream", "reasoning_effort"]
    gateway.minimax.config.reasoning_efforts = ["low", "high"]
    _reasoner_upstream(monkeypatch, gateway.minimax, _minimax_frames())

    body = {"model": MINIMAX, "messages": QUESTION, "stream": True, "reasoning_effort": "high"}
    await _leave_after(gateway, "/v1/chat/completions", body, MARKER, seconds=0.5)
    await gateway.charged()

    (row,) = gateway.rows
    stripped = estimate_text_tokens(ANSWER + MARKER + "\n") + estimate_text_tokens(THINKING_TEXT)
    assert stripped > 0.5 * DEFAULT_HIDDEN_REASONING_RATE
    assert row["usage"]["completion_tokens"] == stripped
    # The time bound was below the estimate: no floor is what it was billed at.
    assert "usage_output_floor" not in row["metadata"]


# --- a hedged race -----------------------------------------------------------------------


def _hedged_routes(gateway) -> tuple[GeminiAdapter, AnthropicAdapter]:
    """A cheaper Gemini route RouteWise picks first, and a faster Claude route it races it with."""
    primary = GeminiAdapter(
        _config(
            HEDGED,
            "gemini",
            "https://gemini.example/v1beta",
            GEMINI_LIMIT,
            endpoint_id=f"{HEDGED}:gemini",
        )
    )
    primary.config.pricing = {"prompt": "1", "completion": "5"}
    primary.http = MagicMock()
    backup = AnthropicAdapter(
        _config(
            HEDGED,
            "anthropic",
            "https://api.anthropic.com",
            CLAUDE_LIMIT,
            endpoint_id=f"{HEDGED}:anthropic",
            provider_model_id="upstream-model",
            supported_params=["temperature", "max_tokens", "top_p", "stream"],
        )
    )
    gateway.table.register_route(HEDGED, [(primary, 1.0), (backup, 1.0)])
    router = gateway.registry.get_router(HEDGED)
    now = time.time()
    for _ in range(10):
        router._latency_profiles[f"{HEDGED}:gemini"].record(now, 100.0)
        router._latency_profiles[f"{HEDGED}:anthropic"].record(now, 1.0)
    return primary, backup


@pytest.mark.parametrize(
    ("seconds", "floor", "bound"),
    [(A_LONG_STREAM, 1500, OUTPUT_CAP_BOUND), (0.5, 1000, DECODE_TIME_BOUND)],
    ids=["long-stop", "honest-stop"],
)
async def test_a_hedged_cut_is_billed_for_the_leg_it_relayed(
    gateway, monkeypatch, seconds, floor, bound
):
    """The primary counted its usage and never answered; the backup's hidden thinking is billed.

    The losing leg's usage used to be billed instead: the relayed leg's floor
    was skipped, and the cut cost the text the client got. The floor counts
    from when the backup was sent, five seconds after the primary.
    """
    primary, _backup = _hedged_routes(gateway)
    counted = {"promptTokenCount": 900, "thoughtsTokenCount": 40, "totalTokenCount": 940}

    async def primary_upstream(*_args, **_kwargs):
        gateway.clock.now += 5.0
        yield "data: " + json.dumps({"usageMetadata": counted})
        await _forever()

    primary.http.stream_post = primary_upstream
    sent = _anthropic_upstream(monkeypatch, [MESSAGE_START, *OMITTED, *ANSWER_FRAMES])

    body = {"model": HEDGED, "messages": QUESTION, "stream": True, "max_tokens": 1500}
    received = await _leave_after(gateway, "/v1/chat/completions", body, MARKER, seconds=seconds)
    charged = await gateway.charged()

    assert ANSWER.strip().encode() in received
    assert sent[0]["max_tokens"] == 1500
    (row,) = gateway.rows
    assert row["status_code"] == 499
    # The backup won the race, and the cut is billed at its price.
    assert row["metadata"]["endpoint_id"] == f"{HEDGED}:anthropic"
    assert row["pricing"]["completion"] == PRICING["completion"]
    # Its floor, not the loser's counts.
    assert row["usage"]["completion_tokens"] == floor
    assert "reasoning_tokens" not in row["usage"]
    assert row["usage"]["prompt_tokens"] != counted["promptTokenCount"]
    assert row["metadata"]["usage_output_floor"] == floor
    assert row["metadata"]["usage_output_floor_bound"] == bound
    assert charged == pytest.approx(_billed(row))


# --- Gemini: usage counted as it goes -------------------------------------------------


def _gemini_frame(text: str, usage: dict[str, int]) -> str:
    frame = {"candidates": [{"content": {"parts": [{"text": text}]}}], "usageMetadata": usage}
    return f"data: {json.dumps(frame)}"


#: Thinking happens before the first text; the frame that carries it counts it.
GEMINI_FRAMES = [
    _gemini_frame(
        ANSWER,
        {
            "promptTokenCount": 900,
            "candidatesTokenCount": 6,
            "thoughtsTokenCount": 25_000,
            "totalTokenCount": 25_906,
        },
    ),
    _gemini_frame(
        MARKER + "\n",
        {
            "promptTokenCount": 900,
            "candidatesTokenCount": 9,
            "thoughtsTokenCount": 25_000,
            "totalTokenCount": 25_909,
        },
    ),
]


def _gemini_upstream(adapter: GeminiAdapter) -> None:
    async def stream_post(*_args, **_kwargs):
        for frame in GEMINI_FRAMES:
            await asyncio.sleep(0)
            yield frame
        await _forever()

    adapter.http.stream_post = stream_post


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/v1/chat/completions",
            {"model": GEMINI, "messages": QUESTION, "stream": True},
        ),
        ("/v1/messages", {**_messages_body(), "model": GEMINI}),
    ],
    ids=["chat", "messages"],
)
async def test_gemini_cut_mid_answer_bills_the_usage_it_reported(gateway, path, body):
    _gemini_upstream(gateway.gemini)

    await _leave_after(gateway, path, body, MARKER)
    charged = await gateway.charged()

    (row,) = gateway.rows
    assert row["status_code"] == 499
    assert row["usage"]["prompt_tokens"] == 900
    assert row["usage"]["completion_tokens"] == 9
    assert row["usage"]["reasoning_tokens"] == 25_000
    assert "usage_estimated" not in row["metadata"]
    expected = calculate_cost(
        {"prompt_tokens": 900, "completion_tokens": 9 + 25_000}, row["pricing"]
    )
    assert charged == pytest.approx(float(expected))


#: A long visible answer, so an estimate of it is plainly more than nothing.
STORY = " ".join(f"word{i}" for i in range(400))


def _gemini_serves(adapter: GeminiAdapter, frames: list[str]) -> None:
    async def stream_post(*_args, **_kwargs):
        for frame in frames:
            await asyncio.sleep(0)
            yield frame
        await _forever()

    adapter.http.stream_post = stream_post


GEMINI_PATHS = pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/chat/completions", {"model": GEMINI, "messages": QUESTION, "stream": True}),
        ("/v1/messages", {**_messages_body(max_tokens=4000), "model": GEMINI}),
    ],
    ids=["chat", "messages"],
)


@GEMINI_PATHS
async def test_gemini_usage_without_an_answer_count_bills_the_relayed_answer(gateway, path, body):
    """A frame's metadata may count only the prompt: the answer relayed is still billed."""
    prompt_only = {"promptTokenCount": 900, "totalTokenCount": 900}
    _gemini_serves(
        gateway.gemini,
        [_gemini_frame(STORY, prompt_only), _gemini_frame(MARKER + "\n", prompt_only)],
    )

    await _leave_after(gateway, path, body, MARKER)
    charged = await gateway.charged()

    (row,) = gateway.rows
    assert row["status_code"] == 499
    assert row["usage"]["prompt_tokens"] == 900  # the upstream's own count
    relayed = estimate_text_tokens(STORY + MARKER + "\n")
    assert row["usage"]["completion_tokens"] == relayed > 400
    assert row["metadata"]["usage_estimated"] is True
    assert charged == pytest.approx(_billed(row))
    assert charged == pytest.approx(
        float(calculate_cost({"prompt_tokens": 900, "completion_tokens": relayed}, row["pricing"]))
    )


@GEMINI_PATHS
async def test_gemini_thinking_counted_before_the_answer_bills_both(gateway, path, body):
    """Thoughts counted, the answer not yet: billed the thoughts and the answer relayed."""
    thoughts_only = {
        "promptTokenCount": 900,
        "thoughtsTokenCount": 25_000,
        "totalTokenCount": 25_900,
    }
    _gemini_serves(
        gateway.gemini,
        [_gemini_frame(STORY, thoughts_only), _gemini_frame(MARKER + "\n", thoughts_only)],
    )

    await _leave_after(gateway, path, body, MARKER)
    charged = await gateway.charged()

    (row,) = gateway.rows
    relayed = estimate_text_tokens(STORY + MARKER + "\n")
    assert row["usage"]["completion_tokens"] == relayed
    assert row["usage"]["reasoning_tokens"] == 25_000
    # Raised with the completion, the total still says the two are apart.
    assert row["usage"]["total_tokens"] == 25_900 + relayed
    assert row["metadata"]["usage_estimated"] is True
    expected = calculate_cost(
        {"prompt_tokens": 900, "completion_tokens": relayed + 25_000}, row["pricing"]
    )
    assert charged == pytest.approx(float(expected))


# --- the /v1/messages rules, one at a time --------------------------------------------

THOUGHT = {"type": "thinking", "thinking": "", "signature": "EqQB"}
SAID = {"type": "text", "text": "The answer is 42."}


def _acc(*blocks: dict[str, Any]) -> dict[str, Any]:
    return {"usage": {"input_tokens": 1200, "output_tokens": 1}, "content": list(blocks)}


def _record(cap: int | None = None) -> DispatchRecord:
    """A dispatch record; with *cap*, one an adapter told of reasoning out of sight."""
    record = DispatchRecord()
    if cap is not None:
        record.on_hidden_reasoning(cap)
    return record


TOOL_CALL = {"type": "tool_use", "id": "toolu_1", "name": "answer_B", "input": {}}


@pytest.mark.parametrize(
    ("blocks", "cap", "floor"),
    [
        ((THOUGHT, SAID), 64_000, 64_000),
        (({**THOUGHT, "thinking": "Weighed X."},), 700, 700),
        ((THOUGHT, TOOL_CALL), 3000, 3000),
        ((THOUGHT, {**TOOL_CALL, "input": "{"}), 3000, 3000),
        ((THOUGHT,), 64_000, 0),
        (({"type": "redacted_thinking", "data": "EmwK"},), 64_000, 0),
        ((SAID,), None, 0),
        ((THOUGHT, SAID), None, 0),
        ((SAID,), 0, 0),
    ],
    ids=[
        "answer",
        "thinking-summary",
        "tool-call-without-arguments",
        "tool-call-cut-mid-arguments",
        "nothing-generated-relayed",
        "only-redacted-thinking",
        "no-hidden-reasoning",
        "a-thinking-block-no-adapter-reported",
        "no-cap-known",
    ],
)
def test_the_messages_floor_is_the_reported_cap_once_output_was_relayed(blocks, cap, floor):
    """Not the client's body: the floor takes no payload, only what the adapter reported.

    The record has no send time, so nothing bounds the cap by the time it ran.
    """
    got = anthropic_messages._hidden_reasoning_floor(_acc(*blocks), _record(cap))
    assert got.tokens == floor
    assert got.bound == (OUTPUT_CAP_BOUND if floor else None)


@pytest.mark.parametrize(
    ("acc", "relayed"),
    [
        (None, False),
        ({"content": []}, False),
        (_acc(THOUGHT), False),
        (_acc({"type": "redacted_thinking", "data": "EmwK"}), False),
        (_acc({"type": "text", "text": ""}), False),
        (_acc(TOOL_CALL), True),
        (_acc({"type": "tool_use", "id": "toolu_1"}), True),
        (_acc(SAID), True),
        (_acc({**THOUGHT, "thinking": "Weighed X."}), True),
    ],
    ids=[
        "none",
        "empty",
        "omitted-thinking",
        "redacted-thinking",
        "empty-text",
        "tool-call",
        "tool-call-start-without-a-name",
        "text",
        "thinking-summary",
    ],
)
def test_what_counts_as_relayed_output(acc, relayed):
    assert anthropic_messages._relayed_output(acc) is relayed


def test_resolve_stream_usage_bills_at_least_the_floor():
    usage, estimated = anthropic_messages._resolve_stream_usage(
        {"input_tokens": 0, "output_tokens": 0},
        _acc(THOUGHT, SAID),
        _messages_body(max_tokens=700),
        output_floor=700,
    )

    assert (usage["input_tokens"], usage["output_tokens"], estimated) == (1200, 700, True)


ANSWERED = _acc({"type": "text", "text": STORY})


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        (
            {"prompt_tokens": 900, "completion_tokens": 0, "total_tokens": 900},
            lambda relayed: (relayed, 900 + relayed, True),
        ),
        (
            {"prompt_tokens": 900, "completion_tokens": 3},
            lambda relayed: (relayed, None, True),
        ),
        (
            {"prompt_tokens": 900, "completion_tokens": 5_000, "total_tokens": 5_900},
            lambda _relayed: (5_000, 5_900, False),
        ),
    ],
    ids=["no-answer-count", "an-answer-count-behind", "an-answer-count-ahead"],
)
def test_reported_usage_bills_at_least_the_relayed_output(reported, expected):
    """``(completion, total, raised)``: a missing total stays missing, a reported one keeps up."""
    relayed = estimate_text_tokens(STORY)
    assert 3 < relayed < 5_000

    usage, raised = anthropic_messages._with_reported_usage(
        {"input_tokens": 0, "output_tokens": 0}, reported, ANSWERED
    )

    record = usage[OPENAI_USAGE_SINK_KEY]
    assert record["prompt_tokens"] == 900
    assert (record["completion_tokens"], record["total_tokens"], raised) == expected(relayed)


def test_reported_reasoning_counts_the_thinking_text_relayed():
    """A reported reasoning count covers the thinking shown: only the answer raises completion."""
    acc = _acc({**THOUGHT, "thinking": STORY}, SAID)
    reported = {
        "prompt_tokens": 900,
        "completion_tokens": 0,
        "reasoning_tokens": 25_000,
        "total_tokens": 25_900,
    }

    usage, raised = anthropic_messages._with_reported_usage({}, reported, acc)

    record = usage[OPENAI_USAGE_SINK_KEY]
    assert raised is True
    assert record["completion_tokens"] == estimate_text_tokens(SAID["text"])
    assert record["reasoning_tokens"] == 25_000


def test_usage_the_adapter_flushed_is_not_replaced_by_what_it_reported_midway():
    flushed = {"input_tokens": 900, "output_tokens": 31_000}

    usage, raised = anthropic_messages._with_reported_usage(
        flushed, {"prompt_tokens": 900, "completion_tokens": 0}, ANSWERED
    )

    assert (usage, raised) == (flushed, False)
