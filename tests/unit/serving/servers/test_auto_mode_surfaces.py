"""Auto models on the inference surfaces (``serving/auto_mode.py``).

A request naming ``auto-<tier>`` is rewritten to the model the tier chooses and
then served as a request naming that model. The caller is never told which: the
response, its stream and its errors name the auto model. Which model served,
and why, is what the log records, so that is what these tests read.

They drive the real handlers and router: the candidates are three models with
different windows and capabilities, a provider is taken down through the admin
kill switch, and the switch that turns auto on is the runtime setting itself.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from serving.servers.sse import SSEParser
from serving.spend_ledger import SPEND_CHECK_KEY, SpendCheck, SpendLedger
from tests.fixtures.auto_mode_gateway import (
    FRONTIER,
    MID,
    SMALL,
    USER,
    _anthropic,
    _capture_interactive_load,
    _chat,
    _Gateway,
    _Recorder,
)

SESSION = {"X-Session-ID": "session-1"}


@pytest.fixture
def gateway(mock_db_pools, mock_log_store) -> _Gateway:
    return _Gateway(mock_db_pools, mock_log_store)


OPENING = [{"role": "user", "content": "list the files"}]


def _tool_loop() -> list[dict[str, Any]]:
    """The conversation ``OPENING`` began, now returning a tool's result."""
    return [
        *OPENING,
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": "ls", "input": {}}],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "a.py"}],
        },
    ]


# -- Turned off -------------------------------------------------------------------


_SURFACES = (
    pytest.param("/v1/chat/completions", _chat, id="chat-completions"),
    pytest.param("/v1/messages", _anthropic, id="anthropic-messages"),
    pytest.param(
        "/v1/messages/count_tokens",
        lambda model: {"model": model, "messages": [{"role": "user", "content": "hi"}]},
        id="count-tokens",
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "body"), _SURFACES)
async def test_with_the_switch_off_an_auto_model_does_not_exist(gateway, path, body):
    gateway.switch(on=False)

    response = await gateway.post(path, body("auto-balance"))

    assert response.status_code == 404
    assert gateway.served() == []


# -- Chat Completions -------------------------------------------------------------


@pytest.mark.asyncio
async def test_bare_auto_is_the_default_tier(gateway):
    response = await gateway.post("/v1/chat/completions", _chat("auto"))

    assert response.status_code == 200
    assert response.json()["model"] == "auto"
    assert (await gateway.logged())["metadata"]["auto"]["profile"] == "balance"


@pytest.mark.asyncio
async def test_an_upstream_error_does_not_name_the_model(gateway):
    """An upstream's own message quotes its model; the caller sees the auto model instead."""
    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL

    url = URL("https://upstream.example/v1/chat/completions")

    async def overloaded(messages, **params):
        raise aiohttp.ClientResponseError(
            request_info=aiohttp.RequestInfo(url, "POST", CIMultiDictProxy(CIMultiDict()), url),
            history=(),
            status=400,
            message=f"{MID} rejected the request: context too long for {MID}.",
        )

    gateway.adapters[MID].chat_completion = overloaded

    response = await gateway.post("/v1/chat/completions", _chat("auto-balance"))

    assert response.status_code == 400
    assert MID not in response.text
    assert "auto-balance rejected the request" in response.text


@pytest.mark.asyncio
async def test_a_model_the_caller_may_not_use_is_never_chosen(gateway):
    """The admin raised mid-b to admin-only: a free caller's balance goes to frontier-a."""
    gateway.visibility._overrides = {MID: "admin"}

    response = await gateway.post("/v1/chat/completions", _chat("auto-balance"))

    assert response.status_code == 200
    assert gateway.served() == [FRONTIER]
    auto = (await gateway.logged())["metadata"]["auto"]
    assert auto["dropped"] == {MID: "unavailable"}


@pytest.mark.asyncio
async def test_a_grant_reaches_only_the_candidates_it_names(mock_db_pools, mock_log_store):
    gateway = _Gateway(
        mock_db_pools, mock_log_store, user={**USER, "agent_allowed_models": [FRONTIER]}
    )

    response = await gateway.post("/v1/chat/completions", _chat("auto-balance"))

    assert response.status_code == 200
    assert gateway.served() == [FRONTIER]


@pytest.mark.asyncio
async def test_a_tier_the_caller_can_use_none_of_is_an_unknown_model(gateway):
    gateway.visibility._overrides = {SMALL: "admin", MID: "admin"}

    response = await gateway.post("/v1/chat/completions", _chat("auto-fast"))

    assert response.status_code == 404
    assert "auto-fast" in response.text
    assert SMALL not in response.text and MID not in response.text


@pytest.mark.asyncio
async def test_a_tier_whose_usable_models_are_all_down_is_unavailable(gateway):
    gateway.down(MID, FRONTIER)

    response = await gateway.post("/v1/chat/completions", _chat("auto-balance"))

    assert response.status_code == 503
    assert gateway.served() == []


@pytest.mark.asyncio
async def test_a_prompt_too_long_for_the_first_choice_goes_to_a_wider_window(gateway):
    long_prompt = "word " * 40_000  # ~50k tokens estimated, past mid-b's 32k window

    response = await gateway.post(
        "/v1/chat/completions", _chat("auto-balance", [{"role": "user", "content": long_prompt}])
    )

    assert response.status_code == 200
    assert gateway.served() == [FRONTIER]
    assert (await gateway.logged())["metadata"]["auto"]["dropped"] == {MID: "context"}


@pytest.mark.asyncio
async def test_a_request_no_usable_model_can_take_is_refused_as_such(gateway):
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    message = {"role": "user", "content": [{"type": "text", "text": "what is this"}, image]}

    response = await gateway.post("/v1/chat/completions", _chat("auto-fast", [message]))

    assert response.status_code == 400
    assert "image" in response.text
    assert gateway.served() == []


# -- Sessions ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_tool_loop_moves_at_once_when_its_model_goes_down(gateway):
    await gateway.post("/v1/messages", _anthropic("auto-balance", OPENING), SESSION)
    gateway.down(MID)

    response = await gateway.post("/v1/messages", _anthropic("auto-balance", _tool_loop()), SESSION)

    assert response.status_code == 200
    assert await gateway.sessions(2) == [("new", MID), ("forced_switch", FRONTIER)]


# -- Anthropic Messages -----------------------------------------------------------


def _thinking(text: str) -> dict[str, Any]:
    return {"type": "thinking", "thinking": text, "signature": ""}


@pytest.mark.asyncio
async def test_an_anthropic_native_model_is_not_sent_another_models_thinking(
    mock_db_pools, mock_log_store
):
    """mid-b wrote thinking; the session is forced onto frontier-a, which checks signatures.

    Its own thinking from the loop's last step stays, as an upstream with
    thinking enabled requires it there.
    """
    gateway = _Gateway(mock_db_pools, mock_log_store, native_frontier=True)
    await gateway.post("/v1/messages", _anthropic("auto-balance", OPENING), SESSION)
    by_mid = {"role": "assistant", "content": [_thinking("mid"), _tool_loop()[1]["content"][0]]}
    result = _tool_loop()[2]
    gateway.down(MID)

    switched = await gateway.post(
        "/v1/messages", _anthropic("auto-balance", [*OPENING, by_mid, result]), SESSION
    )
    gateway.down()
    by_frontier = {
        "role": "assistant",
        "content": [_thinking("frontier"), {"type": "tool_use", "id": "t2", "name": "cat"}],
    }
    await gateway.post(
        "/v1/messages",
        _anthropic("auto-balance", [*OPENING, by_mid, result, by_frontier, result]),
        SESSION,
    )

    assert switched.json()["model"] == "auto-balance"
    assert await gateway.sessions(3) == [
        ("new", MID),
        ("forced_switch", FRONTIER),
        ("keep", FRONTIER),
    ]
    first, second = gateway.adapters[FRONTIER].calls
    assert [b["type"] for b in first["messages"][1]["content"]] == ["tool_use"]
    assert [b["type"] for b in second["messages"][1]["content"]] == ["tool_use"]
    assert [b["type"] for b in second["messages"][3]["content"]] == ["thinking", "tool_use"]
    prompts = [call.kwargs["prompt"] for call in gateway.log_store.log_request.call_args_list]
    assert all(p[1]["content"][0] == _thinking("mid") for p in prompts if len(p) > 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [1, 4])
async def test_a_native_stream_names_the_auto_model_wherever_it_is_cut(
    mock_db_pools, mock_log_store, length
):
    """Its reads are cut inside lines, and it ends without the last blank line."""
    events = [
        {"type": "message_start", "message": {"id": "msg_1", "model": FRONTIER, "content": []}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "message_stop"},
    ][:length]
    stream = b"\n\n".join(f"data: {json.dumps(event)}".encode() for event in events)

    async def _stream_messages(_body, **_kwargs):
        for offset in range(0, len(stream), 20):
            yield stream[offset : offset + 20]

    gateway = _Gateway(mock_db_pools, mock_log_store, native_frontier=True)
    gateway.adapters[FRONTIER].stream_messages = _stream_messages
    gateway.down(MID)

    response = await gateway.post("/v1/messages", _anthropic("auto-balance", stream=True))

    events[0]["message"]["model"] = "auto-balance"
    received = [json.loads(event.data) for event in SSEParser().feed(response.content)]
    assert received[:length] == events


@pytest.mark.asyncio
async def test_count_tokens_answers_for_an_auto_model(gateway):
    body = {"model": "auto-balance", "messages": [{"role": "user", "content": "hi"}]}

    response = await gateway.post("/v1/messages/count_tokens", body)

    assert response.status_code == 200
    assert response.json()["input_tokens"] > 0
    assert gateway.served() == []


@pytest.mark.asyncio
async def test_count_tokens_for_a_tier_the_caller_can_use_none_of_is_404(gateway):
    gateway.visibility._overrides = {SMALL: "admin", MID: "admin"}
    body = {"model": "auto-fast", "messages": [{"role": "user", "content": "hi"}]}

    response = await gateway.post("/v1/messages/count_tokens", body)

    assert response.status_code == 404


# -- Responses API and the model list ---------------------------------------------


@pytest.mark.asyncio
async def test_the_model_list_offers_each_tier_by_what_its_models_offer(gateway):
    items = {item["id"]: item for item in (await gateway.get("/v1/models")).json()["data"]}

    assert {"auto", "auto-intelligence", "auto-balance", "auto-fast"} <= set(items)
    balance = items["auto-balance"]
    assert balance["context_length"] == 200_000
    assert balance["input_modalities"] == ["image", "text"]
    assert "tools" in balance["supported_features"]
    assert balance["owned_by"] == "auto"


@pytest.mark.asyncio
async def test_the_model_list_leaves_out_a_tier_the_caller_can_use_none_of(gateway):
    gateway.visibility._overrides = {SMALL: "admin", MID: "admin"}

    listed = {item["id"] for item in (await gateway.get("/v1/models")).json()["data"]}

    assert "auto-fast" not in listed
    assert "auto-balance" in listed


@pytest.mark.asyncio
async def test_the_anthropic_model_list_offers_the_tiers_too(gateway):
    response = await gateway.get("/v1/models", {"anthropic-version": "2023-06-01"})

    ids = [item["id"] for item in response.json()["data"]]
    assert ids[-4:] == ["auto", "auto-intelligence", "auto-balance", "auto-fast"]


# -- What admission reserves ------------------------------------------------------


async def _reserve(
    mock_db_pools, mock_log_store, monkeypatch, path: str, body: dict[str, Any]
) -> tuple[Any, list[tuple[str, float, Any]], bytes, SpendLedger]:
    """Send *body* to *path*; return the response and, per upstream call, what it saw.

    Each call records ``(model, reserved, max_tokens)``: the model that
    served, what the caller had reserved while it ran, and the output limit
    the model was sent (None for none). The frontier model costs $15/$75 per
    million tokens, the mid one $1/$2 and the small one $0.10/$0.20.
    """
    ledger = SpendLedger(object())
    check = SpendCheck(
        ledger=ledger,
        user_id=USER["user_id"],
        key_id=None,
        read_at=0.0,
        account_quota_usd=100.0,
        account_spent_usd=0.0,
    )
    gateway = _Gateway(mock_db_pools, mock_log_store, user={**USER, SPEND_CHECK_KEY: check})
    _capture_interactive_load(gateway, monkeypatch)
    # Engine routes, so /v1/completions is served as well.
    monkeypatch.setattr(_Recorder, "serves_text_completions", True, raising=False)
    seen: list[tuple[str, float, Any]] = []
    for model_id, prices in ((FRONTIER, ("15", "75")), (MID, ("1", "2")), (SMALL, ("0.1", "0.2"))):
        adapter = gateway.adapters[model_id]
        adapter.config.pricing = dict(zip(("prompt", "completion"), prices, strict=True))

        async def answer(messages, _original=adapter.chat_completion, _model=model_id, **params):
            reserved = float(ledger._reserved_users[USER["user_id"]][0])
            seen.append((_model, reserved, params.get("max_tokens")))
            return await _original(messages, **params)

        monkeypatch.setattr(adapter, "chat_completion", answer)
    raw = json.dumps(body).encode()

    transport = ASGITransport(app=gateway.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            path, content=raw, headers={"Content-Type": "application/json"}
        )
    return response, seen, raw, ledger


def _frontier_cost(raw: bytes, output_tokens: int) -> float:
    """What *raw* may cost on the frontier model, writing *output_tokens*."""
    return (len(raw) // 4 * 15 + output_tokens * 75) / 1_000_000


_RESERVED_SURFACES = (
    pytest.param(
        "/v1/chat/completions",
        _chat("auto-intelligence", max_tokens=1_500),
        1_500,
        id="chat-completions",
    ),
    pytest.param("/v1/messages", _anthropic("auto-intelligence"), 1_024, id="anthropic-messages"),
    pytest.param(
        "/v1/responses",
        {"model": "auto-intelligence", "input": "hi", "max_output_tokens": 2_000},
        2_000,
        id="responses",
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "body", "output_tokens"), _RESERVED_SURFACES)
async def test_an_auto_request_is_reserved_at_the_dearest_model_its_tier_may_serve(
    mock_db_pools, mock_log_store, monkeypatch, path, body, output_tokens
):
    """Admission reserves before the tier chooses, so at the price of any model it may choose.

    ``auto-intelligence`` may be served by the frontier model, at $15/$75 per
    million tokens, or by the mid one, at $1/$2. Reserved at the flat
    minimum instead, a caller near its limit had every request admitted,
    and any of them may be served by the frontier model.
    """
    response, seen, raw, ledger = await _reserve(
        mock_db_pools, mock_log_store, monkeypatch, path, body
    )

    assert response.status_code == 200
    assert [reserved for _model, reserved, _limit in seen] == [
        pytest.approx(_frontier_cost(raw, output_tokens))
    ]
    assert ledger._reserved_users == {}


#: Requests that carry the output-limit fields their API reads, or one it
#: ignores, set to 1. Each: its path, its body, the output it may write and the
#: limit the model is sent. Chat reads ``max_completion_tokens`` as
#: ``max_tokens``, the smaller of the two.
_IGNORED_FIELDS = (
    pytest.param(
        "/v1/chat/completions",
        _chat("auto-intelligence", max_completion_tokens=30_000, max_tokens=20_000),
        20_000,
        20_000,
        id="chat-max_completion_tokens",
    ),
    pytest.param(
        "/v1/chat/completions",
        _chat("auto-intelligence", max_completion_tokens=10_000, max_tokens=20_000),
        10_000,
        10_000,
        id="chat-max_completion_tokens-smaller",
    ),
    pytest.param(
        "/v1/chat/completions",
        _chat("auto-intelligence", max_completion_tokens=20_000),
        20_000,
        20_000,
        id="chat-max_completion_tokens-alone",
    ),
    pytest.param(
        "/v1/chat/completions",
        _chat("auto-intelligence", max_output_tokens=1),
        32_000,
        None,
        id="chat-max_output_tokens-alone",
    ),
    pytest.param(
        "/v1/completions",
        {
            "model": "auto-intelligence",
            "prompt": "hi",
            "max_completion_tokens": 10_000,
            "max_tokens": 20_000,
        },
        20_000,
        20_000,
        id="completions-max_completion_tokens",
    ),
    pytest.param(
        "/v1/responses",
        {
            "model": "auto-intelligence",
            "input": "hi",
            "max_tokens": 1,
            "max_output_tokens": 20_000,
        },
        20_000,
        20_000,
        id="responses-max_tokens",
    ),
    pytest.param(
        "/v1/responses",
        {"model": "auto-intelligence", "input": "hi", "max_tokens": 1, "max_completion_tokens": 1},
        32_000,
        None,
        id="responses-max_tokens-alone",
    ),
    pytest.param(
        "/v1/messages",
        _anthropic("auto-intelligence", max_tokens=20_000, max_completion_tokens=1),
        20_000,
        20_000,
        id="messages-max_completion_tokens",
    ),
    pytest.param(
        "/v1/chat/completions",
        _chat(FRONTIER, max_output_tokens=1, max_tokens=20_000),
        20_000,
        20_000,
        id="named-model-chat",
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "body", "output_tokens", "sent"), _IGNORED_FIELDS)
async def test_admission_reads_only_the_output_limit_the_api_forwards(
    mock_db_pools, mock_log_store, monkeypatch, path, body, output_tokens, sent
):
    """A field the API ignores, set to 1, no longer shrinks the reservation to $0.01.

    Chat Completions reads ``max_tokens`` and its alias ``max_completion_tokens``
    and forwards the smaller as ``max_tokens``, Messages and text completions
    read ``max_tokens`` and Responses ``max_output_tokens`` alone. Admission read the first of the
    three a body carried, so a request reserved $0.01 while the model was sent
    20,000 tokens, or no limit at all, which may cost $1.50 to $2.40 on the
    frontier model. Without the field its API reads, the request may write
    the model's whole output limit (the frontier model's 32,000).
    """
    response, seen, raw, ledger = await _reserve(
        mock_db_pools, mock_log_store, monkeypatch, path, body
    )

    assert response.status_code == 200
    assert seen == [(FRONTIER, pytest.approx(_frontier_cost(raw, output_tokens)), sent)]
    assert ledger._reserved_users == {}
