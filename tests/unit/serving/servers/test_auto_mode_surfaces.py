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

import asyncio
import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from serving.servers.auth import verify_api_key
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
)

SESSION = {"X-Session-ID": "session-1"}


def _no_auto_headers(response) -> bool:
    return not any(name.lower().startswith("x-auto") for name in response.headers)


@pytest.fixture
def gateway(mock_db_logger, mock_log_store) -> _Gateway:
    return _Gateway(mock_db_logger, mock_log_store)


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


@pytest.mark.asyncio
async def test_with_the_switch_off_the_model_list_has_no_auto_model(gateway):
    gateway.switch(on=False)

    listed = {item["id"] for item in (await gateway.get("/v1/models")).json()["data"]}

    assert listed == {FRONTIER, MID, SMALL}


@pytest.mark.asyncio
async def test_a_request_naming_a_model_is_untouched(gateway):
    response = await gateway.post("/v1/chat/completions", _chat(MID))

    assert response.status_code == 200
    assert response.json()["model"] == MID
    logged = await gateway.logged()
    assert logged["model_id"] == MID
    assert "auto" not in logged["metadata"]


# -- Chat Completions -------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_is_served_by_the_first_choice_and_names_only_the_auto_model(gateway):
    response = await gateway.post("/v1/chat/completions", _chat("auto-balance"), SESSION)

    assert response.status_code == 200
    assert response.json()["model"] == "auto-balance"
    assert MID not in response.text
    assert _no_auto_headers(response)
    assert gateway.served() == [MID]
    logged = await gateway.logged()
    assert logged["model_id"] == MID
    assert logged["request_payload"]["model"] == "auto-balance"
    auto = logged["metadata"]["auto"]
    assert auto["requested"] == "auto-balance"
    assert auto["profile"] == "balance"
    assert auto["chosen"] == MID
    assert auto["ranked"] == [MID, FRONTIER]
    assert auto["session_action"] == "new"
    assert auto["session_source"] == "declared"
    assert auto["profile_version"]
    assert auto["scorer_version"] == "static-1"


@pytest.mark.asyncio
async def test_bare_auto_is_the_default_tier(gateway):
    response = await gateway.post("/v1/chat/completions", _chat("auto"))

    assert response.status_code == 200
    assert response.json()["model"] == "auto"
    assert (await gateway.logged())["metadata"]["auto"]["profile"] == "balance"


@pytest.mark.asyncio
async def test_every_chunk_of_a_streamed_chat_names_the_auto_model(gateway):
    response = await gateway.post("/v1/chat/completions", _chat("auto-balance", stream=True))

    assert response.status_code == 200
    assert gateway.served() == [MID]
    assert MID not in response.text
    assert response.text.count('"model": "auto-balance"') >= 2  # the role chunk and the reply
    assert _no_auto_headers(response)


@pytest.mark.asyncio
async def test_streamed_auto_chat_counts_on_the_concrete_model_until_eof(gateway, monkeypatch):
    load = _capture_interactive_load(gateway, monkeypatch)
    entered = asyncio.Event()
    release = asyncio.Event()
    adapter = gateway.adapters[MID]

    async def held_stream(messages, **params):
        adapter._record(messages, params)
        entered.set()
        yield adapter.format_stream_chunk(model=MID, content="ok")
        await release.wait()
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(adapter, "stream_chat_completion", held_stream)
    task = asyncio.create_task(
        gateway.post("/v1/chat/completions", _chat("auto-balance", stream=True))
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        assert load.in_flight(MID) == 1
        assert load.in_flight("auto-balance") == 0
    finally:
        release.set()

    assert (await task).status_code == 200
    assert load.in_flight(MID) == 0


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
async def test_the_candidates_effort_is_applied_unless_the_caller_chose_one(gateway):
    await gateway.post("/v1/chat/completions", _chat("auto-intelligence"))
    await gateway.post("/v1/chat/completions", _chat("auto-intelligence", reasoning_effort="low"))

    first, second = gateway.adapters[FRONTIER].calls
    assert first["params"]["reasoning_effort"] == "high"
    assert second["params"]["reasoning_effort"] == "low"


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
async def test_a_grant_reaches_only_the_candidates_it_names(mock_db_logger, mock_log_store):
    gateway = _Gateway(
        mock_db_logger, mock_log_store, user={**USER, "agent_allowed_models": [FRONTIER]}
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
async def test_a_session_stays_on_its_model_in_a_tool_loop_and_moves_at_the_next_turn(gateway):
    """mid-b is down, so the session starts on frontier-a; mid-b recovers mid-loop."""
    gateway.down(MID)
    await gateway.post("/v1/messages", _anthropic("auto-balance", OPENING), SESSION)
    gateway.down()

    await gateway.post("/v1/messages", _anthropic("auto-balance", _tool_loop()), SESSION)
    await gateway.post(
        "/v1/messages",
        _anthropic(
            "auto-balance",
            [
                *_tool_loop(),
                {"role": "assistant", "content": [{"type": "text", "text": "a.py"}]},
                {"role": "user", "content": "now read it"},
            ],
        ),
        SESSION,
    )

    assert gateway.served() == [FRONTIER, FRONTIER, MID]
    assert await gateway.sessions(3) == [
        ("new", FRONTIER),
        ("keep", FRONTIER),
        ("turn_switch", MID),
    ]


@pytest.mark.asyncio
async def test_a_tool_loop_moves_at_once_when_its_model_goes_down(gateway):
    await gateway.post("/v1/messages", _anthropic("auto-balance", OPENING), SESSION)
    gateway.down(MID)

    response = await gateway.post("/v1/messages", _anthropic("auto-balance", _tool_loop()), SESSION)

    assert response.status_code == 200
    assert await gateway.sessions(2) == [("new", MID), ("forced_switch", FRONTIER)]


@pytest.mark.asyncio
async def test_a_conversation_in_the_same_session_keeps_its_own_model(gateway):
    """A subagent's conversation, under the session of the main one, is ranked as new.

    The main conversation fell back to frontier-a and is in its tool loop. A
    subagent starts after mid-b recovered and gets mid-b; the main loop stays.
    """
    gateway.down(MID)
    await gateway.post("/v1/messages", _anthropic("auto-balance", OPENING), SESSION)
    gateway.down()

    await gateway.post(
        "/v1/messages",
        _anthropic("auto-balance", [{"role": "user", "content": "search the docs"}]),
        SESSION,
    )
    await gateway.post("/v1/messages", _anthropic("auto-balance", _tool_loop()), SESSION)

    assert await gateway.sessions(3) == [
        ("new", FRONTIER),
        ("new", MID),
        ("keep", FRONTIER),
    ]


@pytest.mark.asyncio
async def test_sessions_are_kept_per_caller(mock_db_logger, mock_log_store):
    """Another caller declaring the same session id does not inherit its model."""
    gateway = _Gateway(mock_db_logger, mock_log_store)
    gateway.down(MID)
    await gateway.post("/v1/messages", _anthropic("auto-balance", OPENING), SESSION)
    gateway.down()
    other = {**USER, "user_id": "user-2"}
    gateway.app.dependency_overrides[verify_api_key] = lambda: other

    await gateway.post("/v1/messages", _anthropic("auto-balance", _tool_loop()), SESSION)

    assert await gateway.sessions(2) == [("new", FRONTIER), ("new", MID)]


# -- Anthropic Messages -----------------------------------------------------------


def _thinking(text: str) -> dict[str, Any]:
    return {"type": "thinking", "thinking": text, "signature": ""}


@pytest.mark.asyncio
async def test_an_anthropic_native_model_is_not_sent_another_models_thinking(
    mock_db_logger, mock_log_store
):
    """mid-b wrote thinking; the session is forced onto frontier-a, which checks signatures.

    Its own thinking from the loop's last step stays, as an upstream with
    thinking enabled requires it there.
    """
    gateway = _Gateway(mock_db_logger, mock_log_store, native_frontier=True)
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
async def test_messages_is_served_and_logged_under_the_chosen_model(gateway):
    response = await gateway.post("/v1/messages", _anthropic("auto-intelligence"), SESSION)

    assert response.status_code == 200
    assert response.json()["model"] == "auto-intelligence"
    assert _no_auto_headers(response)
    assert gateway.served() == [FRONTIER]
    assert gateway.last_call(FRONTIER)["params"]["reasoning_effort"] == "high"
    logged = await gateway.logged()
    assert logged["model_id"] == FRONTIER
    assert logged["request_payload"]["model"] == "auto-intelligence"
    assert "output_config" not in logged["request_payload"]
    assert logged["metadata"]["alias_input"] is None
    assert logged["metadata"]["auto"]["effort_applied"] == "high"


@pytest.mark.asyncio
async def test_a_streamed_message_names_the_auto_model(gateway):
    response = await gateway.post("/v1/messages", _anthropic("auto-balance", stream=True))

    assert response.status_code == 200
    assert gateway.served() == [MID]
    assert "event: message_start" in response.text
    assert '"model": "auto-balance"' in response.text
    assert MID not in response.text
    assert _no_auto_headers(response)


@pytest.mark.asyncio
async def test_messages_with_tools_skips_a_model_that_would_drop_them(gateway):
    tools = [{"name": "ls", "description": "list", "input_schema": {"type": "object"}}]

    response = await gateway.post("/v1/messages", _anthropic("auto-fast", tools=tools))

    assert response.status_code == 200
    assert gateway.served() == [MID]
    assert gateway.last_call(MID)["params"]["reasoning_effort"] == "low"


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
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
async def test_the_responses_api_names_the_auto_model(gateway, stream):
    response = await gateway.post(
        "/v1/responses", {"model": "auto-balance", "input": "hi", "stream": stream}
    )

    assert response.status_code == 200
    assert gateway.served() == [MID]
    assert "auto-balance" in response.text
    assert MID not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body"),
    [
        pytest.param(
            "/v1/responses",
            {"model": "auto-balance", "input": "hi"},
            id="responses-direct-delegate",
        ),
        pytest.param("/completion", _chat("auto-balance"), id="legacy-direct-delegate"),
        pytest.param(
            "/v1/completions",
            {"model": "auto-balance", "prompt": "hi"},
            id="openai-legacy-completions",
        ),
        pytest.param("/v1/messages", _anthropic("auto-balance"), id="anthropic"),
    ],
)
async def test_unary_auto_surfaces_retarget_concrete_load(gateway, monkeypatch, path, body):
    load = _capture_interactive_load(gateway, monkeypatch)
    entered = asyncio.Event()
    release = asyncio.Event()
    adapter = gateway.adapters[MID]
    original = adapter.chat_completion

    async def held_completion(messages, **params):
        entered.set()
        await release.wait()
        return await original(messages, **params)

    monkeypatch.setattr(adapter, "chat_completion", held_completion)
    task = asyncio.create_task(gateway.post(path, body))
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        assert load.in_flight(MID) == 1
        assert load.in_flight("auto-balance") == 0
    finally:
        release.set()

    assert (await task).status_code == 200
    assert load.in_flight(MID) == 0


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
    mock_db_logger, mock_log_store, monkeypatch, path: str, body: dict[str, Any]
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
    gateway = _Gateway(mock_db_logger, mock_log_store, user={**USER, SPEND_CHECK_KEY: check})
    _capture_interactive_load(gateway, monkeypatch)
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
    mock_db_logger, mock_log_store, monkeypatch, path, body, output_tokens
):
    """Admission reserves before the tier chooses, so at the price of any model it may choose.

    ``auto-intelligence`` may be served by the frontier model, at $15/$75 per
    million tokens, or by the mid one, at $1/$2. Reserved at the flat
    minimum instead, a caller near its limit had every request admitted,
    and any of them may be served by the frontier model.
    """
    response, seen, raw, ledger = await _reserve(
        mock_db_logger, mock_log_store, monkeypatch, path, body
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
        10_000,
        10_000,
        id="legacy-completions-max_completion_tokens",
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
    mock_db_logger, mock_log_store, monkeypatch, path, body, output_tokens, sent
):
    """A field the API ignores, set to 1, no longer shrinks the reservation to $0.01.

    Chat Completions reads ``max_tokens`` and its alias ``max_completion_tokens``
    and forwards the smaller as ``max_tokens``, Messages reads ``max_tokens`` and
    Responses ``max_output_tokens`` alone. Admission read the first of the
    three a body carried, so a request reserved $0.01 while the model was sent
    20,000 tokens, or no limit at all, which may cost $1.50 to $2.40 on the
    frontier model. Without the field its API reads, the request may write
    the model's whole output limit (the frontier model's 32,000).
    """
    response, seen, raw, ledger = await _reserve(
        mock_db_logger, mock_log_store, monkeypatch, path, body
    )

    assert response.status_code == 200
    assert seen == [(FRONTIER, pytest.approx(_frontier_cost(raw, output_tokens)), sent)]
    assert ledger._reserved_users == {}
