"""Requests admitted together cannot overshoot a quota, and every exit gives back its share.

The quota gate read spend from the counters without counting requests still
running, so a caller's concurrent requests could overshoot a limit by up to
the concurrency limit times what one request costs. Admission now reserves
each request's estimated cost against the account's daily and monthly quota
and the key's budgets, in one step with the check, and the reservation is
released when the request ends -- success, failure, stream end, disconnect.
"""

from __future__ import annotations

import asyncio
import types
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Depends, HTTPException
from starlette.requests import Request

from routing.model_selection import parse_auto_config
from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.auto_mode import AUTO_MODE_SETTING_KEY, AutoMode
from serving.config import runtime_settings as runtime_settings_module
from serving.config.runtime_settings import RuntimeSettings
from serving.servers.concurrency import (
    UserConcurrencyLimiter,
    enforce_user_concurrency,
    static_limits_provider,
)
from serving.spend_ledger import SPEND_CHECK_KEY, SpendCheck, ledger_for
from tests.fixtures.auto_mode_gateway import _SettingsStore
from tests.fixtures.completions import DummyAdapter, VisibilityResolver
from tests.fixtures.spend_reservation import (
    KEY_ID,
    LIMITS,
    USER,
    _app,
    _client,
    _store,
    _until,
)


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("API_KEY_SECRET", "test-secret")


def _in_flight(store: MagicMock) -> int:
    entry = ledger_for(store)._reserved_users.get(USER)
    return int(entry[1]) if entry else 0


@pytest.mark.asyncio
async def test_requests_in_flight_count_against_the_quota_until_they_end():
    # $0.035 left and a $0.01 estimate: three fit, the fourth does not.
    store = _store(quota_usd=0.035)
    limiter = UserConcurrencyLimiter(static_limits_provider(LIMITS))
    app = _app(store, limiter)

    async with _client(app) as client:
        held = [asyncio.create_task(client.post("/hold")) for _ in range(3)]
        await _until(lambda: _in_flight(store) == 3)

        refused = await client.post("/hold")
        assert refused.status_code == 429
        body = refused.json()["detail"]
        assert (body["code"], body["scope"], body["window"]) == (
            "budget_exceeded",
            "account",
            "day",
        )
        assert body["spent_usd"] == pytest.approx(0.03)

        app.state.gate.set()
        assert [r.status_code for r in await asyncio.gather(*held)] == [200, 200, 200]
        assert _in_flight(store) == 0
        assert (await client.post("/hold")).status_code == 200
    assert _in_flight(store) == 0
    assert limiter._slots[USER].in_use == 0


@pytest.mark.asyncio
async def test_two_requests_that_passed_the_gate_together_are_admitted_one_at_a_time():
    """Both read the counters before either reserved: admission checks again."""
    store = _store(quota_usd=0.015)  # room for one
    both_reading = asyncio.Event()
    calls = 0
    row = await store.get_auth_context_with_spend("x")

    async def read_together(_key_hash):
        nonlocal calls
        calls += 1
        if calls == 2:
            both_reading.set()
        await both_reading.wait()
        return dict(row)

    store.get_auth_context_with_spend = AsyncMock(side_effect=read_together)
    limiter = UserConcurrencyLimiter(static_limits_provider(LIMITS))
    app = _app(store, limiter)

    async with _client(app) as client:
        first = asyncio.create_task(client.post("/hold"))
        second = asyncio.create_task(client.post("/hold"))
        await _until(lambda: _in_flight(store) == 1 and (first.done() or second.done()))
        app.state.gate.set()
        statuses = sorted(r.status_code for r in await asyncio.gather(first, second))

    assert statuses == [200, 429]
    assert _in_flight(store) == 0
    # The refused one gave its concurrency slot back too.
    assert limiter._slots[USER].in_use == 0


@pytest.mark.asyncio
async def test_a_stream_holds_its_reservation_until_its_body_ends():
    store = _store(quota_usd=1.0)
    app = _app(store, UserConcurrencyLimiter(static_limits_provider(LIMITS)))

    async with _client(app) as client:
        streaming = asyncio.create_task(client.post("/stream"))
        await _until(lambda: _in_flight(store) == 1)
        await asyncio.sleep(0.02)
        assert _in_flight(store) == 1  # the body is still running

        app.state.gate.set()
        response = await streaming
        assert response.status_code == 200
        assert response.text == "one\ntwo\n"
    assert _in_flight(store) == 0


@pytest.mark.asyncio
async def test_a_client_that_goes_away_mid_stream_gives_its_reservation_back():
    store = _store(quota_usd=1.0)
    app = _app(store, UserConcurrencyLimiter(static_limits_provider(LIMITS)))

    async with _client(app) as client:
        streaming = asyncio.create_task(client.post("/stream"))
        await _until(lambda: _in_flight(store) == 1)
        streaming.cancel()
        with pytest.raises(asyncio.CancelledError):
            await streaming
        await _until(lambda: _in_flight(store) == 0)


@pytest.mark.asyncio
async def test_a_failing_handler_gives_its_reservation_back():
    store = _store(quota_usd=1.0)
    app = _app(store, UserConcurrencyLimiter(static_limits_provider(LIMITS)))

    async with _client(app) as client:
        response = await client.post("/raise")

    assert response.status_code == 500
    assert _in_flight(store) == 0


@pytest.mark.asyncio
async def test_in_flight_requests_count_against_the_keys_budget():
    store = _store(quota_usd=100.0, budget_daily_usd=0.015, key_spent_today_usd=0.0)
    app = _app(store, UserConcurrencyLimiter(static_limits_provider(LIMITS)))

    async with _client(app) as client:
        held = asyncio.create_task(client.post("/hold"))
        await _until(lambda: _in_flight(store) == 1)
        refused = await client.post("/hold")
        app.state.gate.set()
        assert (await held).status_code == 200

    assert refused.status_code == 429
    assert refused.json()["detail"]["scope"] == "key"
    assert _in_flight(store) == 0


@pytest.mark.asyncio
async def test_without_a_limiter_the_reservation_is_still_taken_and_released():
    store = _store(quota_usd=0.015)
    app = _app(store, None)  # fail-open admission

    async with _client(app) as client:
        held = asyncio.create_task(client.post("/hold"))
        await _until(lambda: _in_flight(store) == 1)
        refused = await client.post("/hold")
        app.state.gate.set()
        assert (await held).status_code == 200

    assert refused.status_code == 429
    assert _in_flight(store) == 0


@pytest.mark.asyncio
async def test_a_refusal_at_admission_releases_the_slot_it_took():
    """Driven directly: the check finds the budget gone between the gate and admission."""
    store = _store(quota_usd=0.015)
    ledger = ledger_for(store)
    check = SpendCheck(
        ledger=ledger,
        user_id=USER,
        key_id=None,
        read_at=0.0,
        account_quota_usd=0.015,
        account_spent_usd=0.0,
    )
    taken, _ = check.admit()  # someone else got there first
    limiter = UserConcurrencyLimiter(static_limits_provider(LIMITS))
    request = MagicMock(spec=Request)
    request.url = types.SimpleNamespace(path="/v1/chat/completions")
    user = {"user_id": USER, "role": "free", "is_admin": False, SPEND_CHECK_KEY: check}

    admission = enforce_user_concurrency(
        request,
        user=user,
        limiter=limiter,
        router=None,
        concurrency_resolver=None,
        embedding_adapters={},
    )
    with pytest.raises(HTTPException) as refused:
        await admission.__anext__()

    assert refused.value.status_code == 429
    assert limiter._slots[USER].in_use == 0
    taken.release()
    assert ledger._reserved_users == {}


@pytest.mark.asyncio
async def test_a_caller_without_a_check_is_admitted_without_reserving():
    """A replaced gate (tests) or auth turned off: nothing to reserve against."""
    limiter = UserConcurrencyLimiter(static_limits_provider(LIMITS))
    request = MagicMock(spec=Request)
    admission = enforce_user_concurrency(
        request,
        user={"user_id": USER, "role": "free", "is_admin": False},
        limiter=limiter,
        router=None,
        concurrency_resolver=None,
        embedding_adapters={},
    )

    await admission.__anext__()
    with pytest.raises(StopAsyncIteration):
        await admission.__anext__()
    assert limiter._slots[USER].in_use == 0


@pytest.mark.asyncio
async def test_a_cost_not_yet_written_to_the_counters_counts_at_the_gate():
    """A slow database delays the counters, never the quota."""
    store = _store(quota_usd=0.5)  # the counters read $0 spent
    landed = asyncio.Event()

    async def slow_write(*_args, **_kwargs):
        await landed.wait()

    store.increment_user_cost = AsyncMock(side_effect=slow_write)
    ledger = ledger_for(store)
    ledger.record(USER, 0.495, api_key_id=KEY_ID)  # the last request's cost, being written
    app = _app(store, UserConcurrencyLimiter(static_limits_provider(LIMITS)))
    app.state.gate.set()

    async with _client(app) as client:
        refused = await client.post("/hold")
        landed.set()
        assert await ledger.flush()

    assert refused.status_code == 429
    assert refused.json()["detail"]["spent_usd"] == pytest.approx(0.495)
    store.increment_user_cost.assert_awaited_once()


def _priced_router(prompt: str, completion: str, *, model: str = "pricey") -> Any:
    """A router with one model, *model*, served at these prices (USD per million tokens)."""
    config = types.SimpleNamespace(
        id=model,
        pricing={"prompt": prompt, "completion": completion},
        context_length=200_000,
        max_output_length=32_000,
        model_type="chat",
    )
    route = types.SimpleNamespace(adapters=[(types.SimpleNamespace(config=config), 1.0)])
    return types.SimpleNamespace(routes={model: route})


def _reserved(store: MagicMock) -> float:
    entry = ledger_for(store)._reserved_users.get(USER)
    return float(entry[0]) if entry else 0.0


#: About 100k prompt tokens and 20k of output: $3.00 at $15/$75 per million.
_PRICEY = {
    "model": "pricey",
    "max_tokens": 20_000,
    "messages": [{"role": "user", "content": "x" * 400_000}],
}


@pytest.mark.asyncio
async def test_a_request_reserves_what_it_may_cost():
    """Not a flat $0.01: requests running together count for what they may cost (M19)."""
    store = _store(quota_usd=100.0)
    app = _app(
        store, UserConcurrencyLimiter(static_limits_provider(LIMITS)), _priced_router("15", "75")
    )

    async with _client(app) as client:
        held = asyncio.create_task(client.post("/hold", json=_PRICEY))
        await _until(lambda: _in_flight(store) == 1)
        assert _reserved(store) == pytest.approx(3.0, rel=0.01)
        app.state.gate.set()
        assert (await held).status_code == 200
    assert _reserved(store) == 0.0


#: A short prompt and 20k of output: $1.50 at $75 per million output tokens.
_ESSAY = {
    "model": "pricey",
    "max_tokens": 20_000,
    "messages": [{"role": "user", "content": "write a very long essay"}],
}

#: Requests that may cost dollars: for their prompt, or for the output their
#: ``max_tokens`` or its alias ``max_completion_tokens`` allows, beside an
#: output-limit field the Chat Completions API ignores, set to 1, which must
#: not shrink what the request is reserved at; or of a model registered under
#: an id the Anthropic alias map rewrites, which Chat Completions serves by
#: that id.
_NEAR_THE_QUOTA = (
    pytest.param(_PRICEY, id="long-prompt"),
    pytest.param(_ESSAY, id="long-output"),
    pytest.param(
        {"model": "pricey", "max_completion_tokens": 20_000, "messages": _ESSAY["messages"]},
        id="long-output-max_completion_tokens",
    ),
    pytest.param({**_ESSAY, "max_output_tokens": 1}, id="long-output-max_output_tokens"),
    pytest.param({**_ESSAY, "model": "claude-opus-4-6"}, id="long-output-model-id-an-alias"),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", _NEAR_THE_QUOTA)
async def test_near_the_quota_a_request_holds_what_is_left_and_the_next_waits(body):
    """$0.04 left: the first is admitted (its worst case does not refuse it) and holds it all.

    With a flat $0.01, four of these were admitted, and spent four times what
    one costs past the quota. So were they when the body also set an
    output-limit field the API ignores to 1, which the estimate read first,
    and when the model's id was one the alias map rewrites: the estimate
    looked it up as the alias (``claude-opus-4.6``) and found no route.
    """
    store = _store(quota_usd=1.0, spent_usd=0.96)
    app = _app(
        store,
        UserConcurrencyLimiter(static_limits_provider(LIMITS)),
        _priced_router("15", "75", model=body["model"]),
    )

    async with _client(app) as client:
        first = asyncio.create_task(client.post("/hold", json=body))
        await _until(lambda: _in_flight(store) == 1)
        assert _reserved(store) == pytest.approx(0.04)

        refused = await asyncio.wait_for(client.post("/hold", json=body), 3)

        assert refused.status_code == 429
        assert refused.json()["detail"]["code"] == "budget_exceeded"
        app.state.gate.set()
        assert (await first).status_code == 200
    assert _in_flight(store) == 0


# -- an auto model: reserved before its tier chooses ----------------------------------

#: The default tier and a named one, each of which may choose ``pricey``.
_AUTO_SECTION = {
    "default_profile": "balance",
    "profiles": {
        "balance": {"candidates": [{"model": "cheap"}, {"model": "pricey"}]},
        "intelligence": {"candidates": [{"model": "pricey"}, {"model": "cheap"}]},
    },
}


def _auto_app(store: MagicMock, monkeypatch, visibility: Any = None) -> Any:
    """``_app`` serving ``cheap`` ($0.10/$0.20) and ``pricey`` ($15/$75), and auto models over them."""
    router = FixedRouter()
    for model_id, prompt, completion in (("cheap", "0.1", "0.2"), ("pricey", "15", "75")):
        config = ModelConfig(
            id=model_id,
            name=model_id,
            provider=f"provider-{model_id}",
            base_url="http://test",
            pricing={"prompt": prompt, "completion": completion},
            context_length=200_000,
            max_output_length=32_000,
        )
        router.register_route(model_id, [(DummyAdapter(config), 1.0)])
    app = _app(store, UserConcurrencyLimiter(static_limits_provider(LIMITS)), router)
    app.state.services = types.SimpleNamespace(
        auto_mode=AutoMode(parse_auto_config(_AUTO_SECTION)),
        model_visibility_resolver=visibility,
    )
    monkeypatch.setattr(
        runtime_settings_module,
        "_runtime_settings",
        RuntimeSettings(_SettingsStore({AUTO_MODE_SETTING_KEY: True})),
    )
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("request_body", _NEAR_THE_QUOTA)
@pytest.mark.parametrize("model", ["auto", "auto-intelligence"])
async def test_near_the_quota_an_auto_request_holds_what_is_left_and_the_next_waits(
    monkeypatch, model, request_body
):
    """An auto model is reserved at the dearest model its tier may serve, not a flat $0.01.

    The route chooses the model only after admission. Reserved at the flat
    minimum, four of these were admitted with $0.04 left, each of which may
    cost dollars -- and, with an ignored output-limit field set to 1, still
    were once auto models had their estimate.
    """
    store = _store(quota_usd=1.0, spent_usd=0.96)
    app = _auto_app(store, monkeypatch)
    body = {**request_body, "model": model}

    async with _client(app) as client:
        first = asyncio.create_task(client.post("/hold", json=body))
        await _until(lambda: _in_flight(store) == 1)
        assert _reserved(store) == pytest.approx(0.04)

        refused = await asyncio.wait_for(client.post("/hold", json=body), 3)

        assert refused.status_code == 429
        assert refused.json()["detail"]["code"] == "budget_exceeded"
        app.state.gate.set()
        assert (await first).status_code == 200
    assert _in_flight(store) == 0


@pytest.mark.asyncio
async def test_an_auto_request_reserves_only_for_the_models_the_caller_may_use(monkeypatch):
    """A candidate above the caller's role cannot serve it, so what it costs does not count."""
    store = _store(quota_usd=100.0)
    app = _auto_app(store, monkeypatch, visibility=VisibilityResolver({"pricey": "pro"}))

    async with _client(app) as client:
        held = asyncio.create_task(client.post("/hold", json={**_PRICEY, "model": "auto"}))
        await _until(lambda: _in_flight(store) == 1)
        # About 100k prompt tokens and 20k of output, at $0.10/$0.20 per million.
        assert _reserved(store) == pytest.approx(0.014, rel=0.01)
        app.state.gate.set()
        assert (await held).status_code == 200
    assert _in_flight(store) == 0


@pytest.mark.asyncio
async def test_a_route_that_names_no_api_trusts_no_output_field():
    """Which output limit a request runs with is its API's to say; unsaid, the model's limit.

    About 100k prompt tokens at $15 and the model's 32k of output at $75 per
    million: $3.90, however small a limit the body names.
    """
    store = _store(quota_usd=100.0)
    app = _app(
        store, UserConcurrencyLimiter(static_limits_provider(LIMITS)), _priced_router("15", "75")
    )

    @app.post("/undeclared", dependencies=[Depends(enforce_user_concurrency)])
    async def undeclared() -> dict[str, bool]:
        await app.state.gate.wait()
        return {"ok": True}

    body = {**_PRICEY, "max_tokens": 1, "max_completion_tokens": 1, "max_output_tokens": 1}
    async with _client(app) as client:
        held = asyncio.create_task(client.post("/undeclared", json=body))
        await _until(lambda: _in_flight(store) == 1)
        assert _reserved(store) == pytest.approx(3.9, rel=0.01)
        app.state.gate.set()
        assert (await held).status_code == 200
    assert _in_flight(store) == 0
