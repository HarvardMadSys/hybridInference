"""Experiments on the Messages API: what is copied, where its shadow goes, and how it ends.

The Messages execution picks one route of the model and keeps that route's
health, prefill and admission itself, so a shadow is handed a
``MessagesTarget`` in their place (``MessagesServices.dispatch``). These tests
send Messages requests through a test gateway; the isolation matrix every
surface shares is in ``test_experiment_shadow.py``.
"""

from __future__ import annotations

import asyncio

import aiohttp
import multidict
import pytest
import yarl

from serving.experiments import isolation
from serving.servers.routers import anthropic_messages
from serving.utils import context as req_ctx
from tests.fixtures.experiments import (
    CALLER,
    CANDIDATE,
    EXPERIMENT_ID,
    MODEL,
    Upstream,
    engine_variant,
    gateway,
    model_config,
    running_experiment,
    until,
    with_timeout,
)

PATH = "/v1/messages"


@pytest.fixture(autouse=True)
def _auth_disabled(monkeypatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")


@pytest.fixture(autouse=True)
def _no_breaches():
    isolation.reset_breaches()
    yield
    assert isolation.breaches() == {}, "a shadow's write reached a guard"


def _body(**changes) -> dict:
    body = {"model": MODEL, "max_tokens": 256, "messages": [{"role": "user", "content": "Hi"}]}
    body.update(changes)
    return body


def _http_error(status: int) -> aiohttp.ClientResponseError:
    url = yarl.URL("https://candidate.example.test/v1/chat/completions")
    request = aiohttp.RequestInfo(
        url=url,
        method="POST",
        headers=multidict.CIMultiDictProxy(multidict.CIMultiDict()),
        real_url=url,
    )
    return aiohttp.ClientResponseError(request, (), status=status, message="no")


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
async def test_a_sampled_messages_request_is_paired_with_its_shadow_on_the_target(stream):
    candidate = Upstream(model_config("candidate"), text="B answer", usage=(7, 3))
    gw = await gateway(candidate, user_ctx=CALLER)
    try:
        response = await gw.post(PATH, json_body=_body(stream=stream))
        [row] = await gw.logged()
        await gw.shadows_end()
    finally:
        await gw.close()
    assert response.status_code == 200, response.text
    assert "A answer" in response.text
    assert "B answer" not in response.text
    # The user's row names the sample, and is the only row written.
    tag = row["metadata"]["experiment"]
    assert (tag["id"], tag["version"]) == (EXPERIMENT_ID, 1)
    assert len(gw.log_store.rows) == 1
    [paired] = gw.store.merged().values()
    assert paired.shadow_request_id == tag["shadow_request_id"]
    assert paired.primary_request_id == row["request_id"]
    assert (paired.surface, paired.stream, paired.source_model) == ("messages", stream, MODEL)
    assert paired.primary.endpoint_id == f"{MODEL}:prod"
    assert paired.primary.finish_reason == "end_turn"
    shadow = paired.shadow
    assert (shadow.status, shadow.endpoint_id) == ("ok", CANDIDATE)
    assert shadow.finish_reason == "end_turn"
    assert shadow.response_chars == len("B answer")
    assert paired.primary.response_chars == len("A answer")
    assert shadow.response_hash != paired.primary.response_hash
    if not stream:
        # Priced at the target's price, for the usage it reported.
        assert shadow.prompt_tokens == 7
        assert shadow.cost_usd is not None and shadow.cost_usd > 0
    # The shadow ran as the experiment's, with the user's role and no wait for a slot.
    [call] = candidate.calls
    context = call["context"]
    assert context[req_ctx.SHADOW_RUN] == EXPERIMENT_ID
    assert context[req_ctx.USER_ROLE] == CALLER["role"]
    assert context[req_ctx.UPSTREAM_NO_WAIT] is True
    assert req_ctx.SPEND_RESERVATION not in context
    assert req_ctx.PROJECT_ID not in context


async def test_an_anthropic_name_finds_the_experiment_of_the_model_it_names():
    candidate = Upstream(model_config("candidate"), text="B answer")
    gw = await gateway(candidate, user_ctx=CALLER)
    try:
        # Claude Code marks a long-context request on the model's name.
        response = await gw.post(PATH, json_body=_body(model=f"{MODEL}[1m]"))
        await gw.logged()
        await gw.shadows_end()
    finally:
        await gw.close()
    assert response.status_code == 200, response.text
    [paired] = gw.store.merged().values()
    assert paired.source_model == MODEL
    assert paired.shadow.status == "ok"
    assert len(candidate.calls) == 1


@pytest.mark.parametrize("enabled", [True, False])
async def test_a_call_the_small_budget_reroute_could_take_is_declined_as_rerouted(
    monkeypatch, enabled
):
    async def reroute_enabled() -> bool:
        return enabled

    monkeypatch.setattr(anthropic_messages, "_reroute_enabled", reroute_enabled)
    # A reasoning model on the user's route, asked for a tiny budget.
    prod = Upstream(
        model_config("prod", supported_params=["temperature", "max_tokens", "thinking"]),
        text="A answer",
    )
    candidate = Upstream(model_config("candidate"), text="B answer")
    gw = await gateway(candidate, prod=prod, user_ctx=CALLER)
    try:
        response = await gw.post(PATH, json_body=_body(max_tokens=16))
        await gw.logged()
        await gw.shadows_end()
    finally:
        await gw.close()
    assert response.status_code == 200, response.text
    [paired] = gw.store.merged().values()
    if enabled:
        # The user's request may be served by another model: no shadow compares with it.
        assert paired.decline_reason == "rerouted"
        assert paired.shadow is None
        assert candidate.calls == []
    else:
        assert paired.decline_reason is None
        assert paired.shadow.status == "ok"


async def test_a_messages_shadow_whose_target_goes_silent_ends_as_a_stream_timeout(monkeypatch):
    monkeypatch.setattr(anthropic_messages, "_KEEPALIVE_INTERVAL", 0.01)
    monkeypatch.setattr(anthropic_messages, "_MAX_FIRST_FRAME_IDLE", 0.05)
    gate = asyncio.Event()
    candidate = Upstream(model_config("candidate"), text="B answer", gate=gate)
    experiment = with_timeout(running_experiment(variant=engine_variant(route_id=CANDIDATE)), 5.0)
    gw = await gateway(candidate, experiments=(experiment,), user_ctx=CALLER)
    try:
        response = await gw.post(PATH, json_body=_body(stream=True))
        await gw.logged()
        await gw.shadows_end()
    finally:
        gate.set()
        await gw.close()
    assert response.status_code == 200, response.text
    assert "A answer" in response.text
    [paired] = gw.store.merged().values()
    # Ended by the execution's own idle limit, well before the experiment's timeout.
    assert (paired.shadow.status, paired.shadow.error_class) == ("timeout", "stream_idle")
    assert paired.shadow.latency_ms < 5000
    assert gw.runner._backoff.remaining(CANDIDATE) > 0


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
async def test_a_failing_messages_target_is_read_from_what_it_raised_and_backed_off(stream):
    candidate = Upstream(model_config("candidate"), text="B answer", error=_http_error(429))
    gw = await gateway(candidate, user_ctx=CALLER)
    try:
        response = await gw.post(PATH, json_body=_body(stream=stream))
        await gw.logged()
        await gw.shadows_end()
    finally:
        await gw.close()
    assert response.status_code == 200, response.text
    [paired] = gw.store.merged().values()
    shadow = paired.shadow
    assert (shadow.status, shadow.error_class, shadow.status_code) == ("error", "http_429", 429)
    assert shadow.endpoint_id == CANDIDATE
    assert gw.runner._backoff.remaining(CANDIDATE) > 0
    # The user's endpoints never heard of it.
    assert CANDIDATE not in gw.router.endpoint_health_registry.snapshot()


async def test_a_messages_request_answered_with_an_error_is_paired_without_waiting_for_a_row():
    candidate = Upstream(model_config("candidate"), text="B answer")
    gw = await gateway(candidate, user_ctx=CALLER)
    try:
        body = _body()
        del body["max_tokens"]
        response = await gw.post(PATH, json_body=body)
        await gw.shadows_end()
        # The answer stands for the row the refusal never logs: no grace to wait out.
        await until(lambda: bool(gw.store.rows), seconds=2.0)
    finally:
        await gw.close()
    assert response.status_code == 400, response.text
    assert gw.log_store.rows == []
    [paired] = gw.store.merged().values()
    assert paired.primary.status_code == 400
    assert paired.primary.error == "Missing required field: max_tokens"
    # The shadow is refused alike, with nothing sent.
    assert (paired.shadow.status, paired.shadow.status_code) == ("error", 400)
    assert candidate.calls == []


async def test_a_messages_shadow_refused_for_its_caller_writes_no_rejection_row():
    lab = Upstream(model_config("one", model="lab"), text="lab answer")
    candidate = Upstream(model_config("candidate", model="lab"), text="B answer")
    experiment = running_experiment(
        source_model="lab", variant=engine_variant(model="lab", route_id="lab:candidate")
    )
    gw = await gateway(
        experiments=(experiment,),
        extra_routes={"lab": [(lab, 1.0), (candidate, 0.0)]},
        roles={"lab": "admin"},
        user_ctx=CALLER,
    )
    try:
        response = await gw.post(PATH, json_body=_body(model="lab"))
        await gw.shadows_end()
        await until(lambda: bool(gw.store.rows), seconds=2.0)
    finally:
        await gw.close()
    # The user may not use the model; nor may their shadow, which says so to
    # no one: a rejection row of its own would be a guard's breach.
    assert response.status_code == 404, response.text
    [paired] = gw.store.merged().values()
    assert paired.primary.status_code == 404
    assert (paired.shadow.status, paired.shadow.status_code) == ("error", 404)
    assert lab.calls == candidate.calls == []
