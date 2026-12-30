"""Experiments on the Messages API: what is copied, where its shadow goes, and how it ends.

The Messages execution picks one route of the model and keeps that route's
health, prefill and admission itself, so a shadow is handed a
``MessagesTarget`` in their place (``MessagesServices.dispatch``). These tests
send Messages requests through a test gateway; the isolation matrix every
surface shares is in ``test_experiment_shadow.py``.
"""

from __future__ import annotations

import asyncio

import pytest

from serving.experiments import isolation
from serving.surfaces.messages import streaming as messages_streaming
from tests.fixtures.experiments import (
    CALLER,
    CANDIDATE,
    MODEL,
    Upstream,
    engine_variant,
    gateway,
    model_config,
    offer_experiments,
    running_experiment,
    until,
    with_timeout,
)

PATH = "/v1/messages"


@pytest.fixture(autouse=True)
def _auth_disabled(monkeypatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    offer_experiments(monkeypatch)


@pytest.fixture(autouse=True)
def _no_breaches():
    isolation.reset_breaches()
    yield
    assert isolation.breaches() == {}, "a shadow's write reached a guard"


def _body(**changes) -> dict:
    body = {"model": MODEL, "max_tokens": 256, "messages": [{"role": "user", "content": "Hi"}]}
    body.update(changes)
    return body


@pytest.mark.parametrize("enabled", [True, False])
async def test_a_call_the_small_budget_reroute_could_take_is_declined_as_rerouted(
    monkeypatch, enabled
):
    from serving.surfaces.messages import preparation as messages_preparation

    async def reroute_enabled() -> bool:
        return enabled

    monkeypatch.setattr(messages_preparation, "_reroute_enabled", reroute_enabled)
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
    monkeypatch.setattr(messages_streaming, "_KEEPALIVE_INTERVAL", 0.01)
    monkeypatch.setattr(messages_streaming, "_MAX_FIRST_FRAME_IDLE", 0.05)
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
