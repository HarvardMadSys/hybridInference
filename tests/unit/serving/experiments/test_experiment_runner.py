"""The runner: sampling a request, starting or declining its shadow, ending shadows, pairing arms.

Driven through the runner of a test gateway (``tests.fixtures.experiments``),
whose ``chat-a`` users are served by ``prod`` and whose experiment sends each
shadow to ``chat-a``'s weight-0 route ``candidate``. Requests are handed to
the runner as the copy point hands them (``ExperimentRunner.capture``), and the
user's arm as the request logger hands it (``observe_log``).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from decimal import Decimal
from types import SimpleNamespace

import aiohttp
import multidict
import pytest
import yarl
from starlette.datastructures import Headers

from routing import prefill_load
from serving.config.experiments import (
    EXPERIMENTS_ENABLED_KEY,
    MAX_IN_FLIGHT_KEY,
    ExperimentCaps,
    ExperimentFilters,
)
from serving.experiments import observe, runner as runner_module
from serving.experiments.context import ExperimentFork
from serving.experiments.edge import Capture
from serving.storage.experiment_store import ArmOutcome, DailySpend
from serving.surfaces.context import BatchAttribution, ClientOrigin
from serving.utils import context as req_ctx
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.experiments import (
    CALLER,
    CANDIDATE,
    EXPERIMENT_ID,
    MODEL,
    PRICING,
    FakeResultStore,
    FakeSettings,
    Upstream,
    engine_variant,
    gateway,
    model_config,
    prompt_variant,
    reply,
    running_experiment,
    until,
    with_timeout,
)

_MESSAGES = [{"role": "user", "content": "Hi"}]


@pytest.fixture(autouse=True)
def _auth_disabled(monkeypatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")


def _capture(
    body: dict | None = None,
    *,
    surface: str = "chat",
    user_ctx: dict | None = None,
    batch: BatchAttribution | None = None,
    route_path: str = "/v1/chat/completions",
) -> Capture:
    """A request as the copy point hands it over."""
    body = {"model": MODEL, "messages": _MESSAGES, **(body or {})}
    ip = ClientIpInfo(
        client_ip="203.0.113.7",
        peer_ip="203.0.113.7",
        source="peer",
        trusted_proxy_headers=False,
        resolved=True,
    )
    origin = ClientOrigin(
        resolve_ip=lambda: ip,
        user_agent="pytest",
        referer=None,
        route_path=route_path,
        authorization_header=True,
        headers=Headers({"x-route-pin": "ignored", "x-session-id": "conv-1"}),
    )
    return Capture(
        surface=surface,
        body=body,
        raw_body=json.dumps(body).encode(),
        origin=origin,
        user_ctx=user_ctx if user_ctx is not None else CALLER,
        batch=batch,
    )


def _row(**changes) -> dict:
    """The user's ``api_logs`` row, as the request logger hands it over."""
    row = {
        "request_id": "req_1",
        "model_id": MODEL,
        "response": reply("A answer"),
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "latency_ms": 50,
        "status_code": 200,
        "metadata": {"endpoint_id": f"{MODEL}:prod"},
        "pricing": PRICING,
    }
    row.update(changes)
    return row


def _experiment(**changes):
    changes.setdefault("variant", engine_variant(route_id=CANDIDATE))
    return running_experiment(**changes)


def _candidate(**kwargs) -> Upstream:
    return Upstream(model_config("candidate"), text="B answer", **kwargs)


async def _gateway(candidate=None, *experiments, **kwargs):
    return await gateway(
        candidate if candidate is not None else _candidate(),
        experiments=experiments or (_experiment(),),
        user_ctx=CALLER,
        **kwargs,
    )


# -- a sample --------------------------------------------------------------------


async def test_a_sampled_request_starts_its_shadow_and_is_paired_with_the_users_row():
    candidate = _candidate()
    gw = await _gateway(candidate)
    try:
        fork = await gw.runner.capture(_capture())
        assert isinstance(fork, ExperimentFork)
        assert (fork.experiment_id, fork.experiment_version) == (EXPERIMENT_ID, 1)
        [task] = gw.runner.running
        assert task.get_name() == f"experiment:{EXPERIMENT_ID}"
        await gw.shadows_end()
        gw.runner.observe_log(fork, "req_1", _row())
        gw.runner.primary_ended(fork)
    finally:
        await gw.close()
    [call] = candidate.calls
    context = call["context"]
    assert context["request_id"] == fork.shadow_request_id
    assert context[req_ctx.SHADOW_RUN] == EXPERIMENT_ID
    assert context[req_ctx.USER_ROLE] == "pro"
    assert context[req_ctx.UPSTREAM_NO_WAIT] is True
    assert req_ctx.PROJECT_ID not in context
    assert req_ctx.SPEND_RESERVATION not in context
    [paired] = gw.store.merged().values()
    assert paired.shadow_request_id == fork.shadow_request_id
    assert (paired.experiment_version, paired.variant_kind) == (1, "engine")
    assert (paired.target_mode, paired.target_model) == ("route", MODEL)
    assert (paired.surface, paired.stream, paired.request_source) == ("chat", False, "interactive")
    assert (paired.user_id, paired.role) == ("u-1", "pro")
    assert paired.primary_request_id == "req_1"
    assert paired.primary.status_code == 200
    assert paired.primary.endpoint_id == f"{MODEL}:prod"
    assert paired.shadow.status == "ok"
    assert paired.shadow.endpoint_id == CANDIDATE
    assert paired.shadow.started_after_ms is not None
    assert gw.runner.counts == {"shadowed": 1, "shadow:ok": 1}
    status = gw.runner.status()
    assert (status["in_flight"], status["handoff_finished"]) == (0, True)


async def test_the_users_arm_may_come_first():
    gate = asyncio.Event()
    gw = await _gateway(_candidate(gate=gate))
    try:
        fork = await gw.runner.capture(_capture())
        gw.runner.observe_log(fork, "req_1", _row())
        gw.runner.primary_ended(fork)
        gate.set()
        await gw.shadows_end()
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.primary.status_code, paired.shadow.status) == (200, "ok")


async def test_only_the_first_row_of_a_request_is_its_arm_and_an_unknown_mark_is_ignored():
    gw = await _gateway()
    try:
        fork = await gw.runner.capture(_capture())
        gw.runner.observe_log(fork, "req_1", _row())
        # A second row of the same request, as an observation that failed after it.
        gw.runner.observe_log(fork, "req_1", _row(status_code=500, error="later"))
        gw.runner.observe_log(ExperimentFork(EXPERIMENT_ID, 1, "shd_unknown"), "req_2", _row())
        await gw.shadows_end()
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    assert paired.primary.status_code == 200
    assert paired.primary.error is None


async def test_a_row_that_cannot_be_read_still_gives_the_users_status(monkeypatch):
    def _broken(log_data):
        raise ValueError("unreadable")

    monkeypatch.setattr(observe, "row_outcome", _broken)
    gw = await _gateway()
    try:
        fork = await gw.runner.capture(_capture())
        gw.runner.observe_log(fork, "req_1", _row(status_code=429))
        await gw.shadows_end()
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    assert paired.primary == ArmOutcome(status_code=429)


async def test_a_request_that_ended_without_a_row_is_paired_with_how_it_ended():
    gw = await _gateway()
    try:
        fork = await gw.runner.capture(_capture())
        gw.runner.primary_ended(fork, arm=ArmOutcome(status_code=503, error="EngineDeclined"))
        await gw.shadows_end()
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    assert paired.primary == ArmOutcome(status_code=503, error="EngineDeclined")
    assert paired.primary_request_id is None


# -- what is not sampled ------------------------------------------------------------


async def test_a_request_not_sampled_or_filtered_out_leaves_no_trace():
    for experiment in (
        _experiment(rate=1e-12),
        _experiment(filters=ExperimentFilters(exclude_roles=("pro",))),
        _experiment(filters=ExperimentFilters(surfaces=("responses",))),
        _experiment(filters=ExperimentFilters(stream="stream")),
    ):
        candidate = _candidate()
        gw = await _gateway(candidate, experiment)
        try:
            with req_ctx.push(request_id="req_fixed"):
                assert await gw.runner.capture(_capture()) is None
        finally:
            await gw.close()
        assert candidate.calls == []
        assert gw.store.rows == []
        assert not gw.runner.counts


async def test_only_a_routed_model_an_experiment_runs_on_is_sampled():
    gw = await _gateway(
        extra_routes={"chat-b": [(Upstream(model_config("b", model="chat-b"), text="x"), 1.0)]}
    )
    try:
        for model in ("chat-b", "auto", "unknown"):
            assert await gw.runner.capture(_capture({"model": model})) is None
    finally:
        await gw.close()
    assert gw.store.rows == []
    assert not gw.runner.counts


async def test_nothing_is_sampled_with_experiments_off_or_while_draining():
    settings = FakeSettings(**{EXPERIMENTS_ENABLED_KEY: False})
    gw = await _gateway(settings=settings)
    try:
        assert not gw.runner.watching()
        assert await gw.runner.capture(_capture()) is None
        settings.values[EXPERIMENTS_ENABLED_KEY] = True
        gw.runner.set_draining(True)
        assert await gw.runner.capture(_capture()) is None
        gw.runner.set_draining(False)
        assert await gw.runner.capture(_capture()) is not None
        await gw.shadows_end()
    finally:
        await gw.close()


async def test_nothing_is_sampled_without_a_fresh_route_inventory(monkeypatch):
    gw = await _gateway()
    monkeypatch.setattr(runner_module, "INVENTORY_STALE_SECONDS", -1.0)
    try:
        assert await gw.runner.capture(_capture()) is None
    finally:
        await gw.close()
    assert gw.runner.counts == {"no_inventory": 1}


async def test_a_body_its_own_execution_refuses_is_not_sampled(monkeypatch):
    def _refused(*args, **kwargs):
        raise ValueError("bad input")

    monkeypatch.setattr(runner_module, "request_messages", _refused)
    gw = await _gateway()
    try:
        assert await gw.runner.capture(_capture()) is None
    finally:
        await gw.close()
    assert gw.runner.counts == {"unreadable_body": 1}


async def test_a_capture_that_fails_leaves_the_request_alone(monkeypatch):
    gw = await _gateway()

    async def _broken(capture):
        raise RuntimeError("bug")

    monkeypatch.setattr(gw.runner, "_capture", _broken)
    try:
        assert await gw.runner.capture(_capture()) is None
        assert await gw.runner.capture(_capture()) is None
    finally:
        await gw.close()
    assert gw.runner.counts == {"capture_error": 2}


# -- declines ---------------------------------------------------------------------


async def _declined(gw, capture=None) -> str:
    """The decline reason of a sample of *capture*, once its row is written."""
    fork = await gw.runner.capture(capture or _capture())
    assert fork is not None
    gw.runner.observe_log(fork, "req_1", _row())
    await until(lambda: fork.shadow_request_id in gw.store.merged())
    paired = gw.store.merged()[fork.shadow_request_id]
    assert paired.shadow is None
    assert paired.primary.status_code == 200
    return paired.decline_reason


async def test_a_request_the_target_cannot_serve_is_declined_not_sent():
    candidate = Upstream(model_config("candidate", context_length=16), text="B answer")
    gw = await _gateway(candidate)
    try:
        long = {"messages": [{"role": "user", "content": "word " * 200}]}
        assert await _declined(gw, _capture(long)) == "capability"
    finally:
        await gw.close()
    assert candidate.calls == []
    assert gw.runner.counts == {"declined:capability": 1}


async def test_a_request_with_no_place_for_the_prompt_change_is_declined_not_sent():
    candidate = _candidate()
    gw = await _gateway(candidate, _experiment(variant=prompt_variant(user="Be concise.")))
    try:
        # No user message to add to: a shadow without the change would not be the variant.
        only_system = _capture({"messages": [{"role": "system", "content": "Sys"}]})
        assert await _declined(gw, only_system) == "prompt_not_editable"
    finally:
        await gw.close()
    assert candidate.calls == []
    assert gw.runner.counts == {"declined:prompt_not_editable": 1}


async def test_a_fault_in_making_the_prompt_change_is_counted_apart_and_logged(monkeypatch, caplog):
    def _broken(*args, **kwargs):
        raise RuntimeError("bug")

    caplog.set_level(logging.ERROR, logger=runner_module.__name__)
    monkeypatch.setattr(runner_module, "change_prompt", _broken)
    candidate = _candidate()
    gw = await _gateway(candidate, _experiment(variant=prompt_variant(user="Be concise.")))
    try:
        # The body was read without fault: the fault is the change's, not an unreadable body.
        assert await gw.runner.capture(_capture()) is None
        assert await gw.runner.capture(_capture()) is None
    finally:
        await gw.close()
    assert candidate.calls == []
    assert gw.runner.counts == {"prompt_change_failed": 2}
    [logged] = [r for r in caplog.records if "changing the prompt" in r.getMessage()]
    assert logged.exc_info is not None


async def test_a_prompt_variant_is_sized_with_the_text_it_adds():
    candidate = Upstream(model_config("candidate", context_length=16), text="B answer")
    long = prompt_variant(system="Explain every step. " * 20)
    short = prompt_variant(system="Be concise.")
    gw = await _gateway(candidate, _experiment(variant=long))
    try:
        # "Hi" fits the target's window; with the instruction added, it would not.
        assert await _declined(gw) == "capability"
    finally:
        await gw.close()
    gw = await _gateway(candidate, _experiment(variant=short))
    try:
        capture = _capture()
        fork = await gw.runner.capture(capture)
        await gw.shadows_end()
        gw.runner.observe_log(fork, "req_1", _row())
        gw.runner.primary_ended(fork)
    finally:
        await gw.close()
    # The copy point read the change, and left the body the user's handler reads alone.
    assert capture.body["messages"] == _MESSAGES
    [call] = candidate.calls
    assert [(m["role"], m["content"]) for m in call["messages"]] == [
        ("system", "Be concise."),
        ("user", "Hi"),
    ]
    [paired] = gw.store.merged().values()
    assert paired.variant_kind == "prompt"
    assert (paired.target_mode, paired.target_model) == ("route", MODEL)


async def test_a_target_gone_since_the_save_declines_samples():
    gw = await _gateway(None, _experiment(variant=engine_variant(route_id="chat-a:gone")))
    try:
        assert await _declined(gw) == "target_unavailable"
    finally:
        await gw.close()


async def test_a_target_backing_off_declines_samples():
    gw = await _gateway()
    gw.runner._backoff.record(CANDIDATE, failed=True)
    try:
        assert await _declined(gw) == "backoff"
    finally:
        await gw.close()


async def test_full_caps_decline_new_samples_rather_than_queue_them():
    for experiment, settings, reason in (
        (
            _experiment(caps=ExperimentCaps(max_in_flight=1, daily_budget_usd=None)),
            FakeSettings(),
            "experiment_cap",
        ),
        (_experiment(), FakeSettings(**{MAX_IN_FLIGHT_KEY: 1}), "global_cap"),
        (
            _experiment(caps=ExperimentCaps(max_in_flight=4, daily_requests=1)),
            FakeSettings(),
            "daily_requests",
        ),
    ):
        gate = asyncio.Event()
        candidate = _candidate(gate=gate)
        gw = await _gateway(candidate, experiment, settings=settings)
        try:
            assert await gw.runner.capture(_capture()) is not None
            assert await _declined(gw) == reason
            gate.set()
            await gw.shadows_end()
        finally:
            gate.set()
            await gw.close()
        assert len(candidate.calls) == 1


async def test_the_daily_budget_counts_what_the_table_holds():
    store = FakeResultStore()
    store.spend = {EXPERIMENT_ID: DailySpend(cost_usd=Decimal("10"), copied=3)}
    gw = await _gateway(store=store)
    try:
        await gw.runner.refresh_spend()
        assert await _declined(gw) == "daily_budget"
    finally:
        await gw.close()


# -- how a shadow ends ----------------------------------------------------------------


async def test_a_shadow_past_its_timeout_is_ended_and_backs_its_target_off():
    gate = asyncio.Event()
    gw = await _gateway(_candidate(gate=gate), with_timeout(_experiment(), 0.1))
    try:
        await gw.runner.capture(_capture())
        await gw.shadows_end()
    finally:
        gate.set()
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.error_class) == ("timeout", "timeout")
    assert gw.runner._backoff.remaining(CANDIDATE) > 0


async def test_a_failing_target_is_backed_off_and_one_refusing_the_request_is_not():
    failing = _candidate(error=aiohttp.ClientConnectionError("refused"))
    gw = await _gateway(failing)
    try:
        await gw.runner.capture(_capture())
        await gw.shadows_end()
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.error_class) == ("error", "connection")
    assert gw.runner._backoff.remaining(CANDIDATE) > 0

    url = yarl.URL("https://candidate.example.test/v1/chat/completions")
    request = aiohttp.RequestInfo(
        url=url,
        method="POST",
        headers=multidict.CIMultiDictProxy(multidict.CIMultiDict()),
        real_url=url,
    )
    refusing = _candidate(error=aiohttp.ClientResponseError(request, (), status=400, message="no"))
    gw = await _gateway(refusing)
    try:
        await gw.runner.capture(_capture())
        await gw.shadows_end()
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.status_code) == ("error", 400)
    assert gw.runner._backoff.remaining(CANDIDATE) == 0


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("off", "experiments_off"),
        ("stale", "config_stale"),
        ("stopped", "experiment_stopped"),
        ("deleted", "experiment_deleted"),
    ],
)
async def test_shadows_are_cancelled_within_a_watch_of_their_experiment_ending(change, reason):
    gate = asyncio.Event()
    candidate = _candidate(gate=gate)
    gw = await _gateway(candidate)
    resolver = gw.runner._resolver
    try:
        await gw.runner.capture(_capture())
        await until(lambda: bool(candidate.calls))
        # Nothing has changed: the shadow is left alone.
        gw.runner.watch_once()
        assert gw.runner.running
        if change == "off":
            gw.runner._settings.values[EXPERIMENTS_ENABLED_KEY] = False
        elif change == "stale":
            resolver.is_ready = False
        elif change == "stopped":
            resolver.experiments[EXPERIMENT_ID] = dataclasses.replace(
                resolver.experiments[EXPERIMENT_ID], state="stopped"
            )
        else:
            del resolver.experiments[EXPERIMENT_ID]
        gw.runner.watch_once()
        await gw.shadows_end()
    finally:
        gate.set()
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", reason)
    # A cancellation says nothing about the target.
    assert gw.runner._backoff.remaining(CANDIDATE) == 0


async def test_a_shadow_cancelled_before_it_ran_releases_its_place_and_writes_its_row():
    gw = await _gateway()
    try:
        await gw.runner.capture(_capture())
        [task] = gw.runner.running
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert gw.runner.status()["in_flight"] == 0
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    assert paired.shadow.status == "cancelled"
    assert paired.shadow.started_after_ms is None


async def test_a_draining_process_cancels_its_shadows_after_a_grace(monkeypatch):
    monkeypatch.setattr(runner_module, "DRAIN_GRACE_SECONDS", 0.05)
    gate = asyncio.Event()
    candidate = _candidate(gate=gate)
    gw = await _gateway(candidate)
    try:
        await gw.runner.capture(_capture())
        await until(lambda: bool(candidate.calls))
        gw.runner.set_draining(True)
        report = gw.runner.handoff_report()
        assert (report["running"], report["finished"]) == (1, False)
        await gw.shadows_end()
    finally:
        gate.set()
        await gw.close()
    [paired] = gw.store.merged().values()
    assert (paired.shadow.status, paired.shadow.error_class) == ("cancelled", "draining")


async def test_stopping_cancels_shadows_still_running_after_the_grace_and_writes_every_row():
    gate = asyncio.Event()
    candidate = _candidate(gate=gate)
    gw = await _gateway(
        candidate, _experiment(caps=ExperimentCaps(max_in_flight=1, daily_budget_usd=None))
    )
    try:
        running = await gw.runner.capture(_capture())
        declined = await gw.runner.capture(_capture())
        await until(lambda: bool(candidate.calls))
    finally:
        await gw.close(grace_s=0.05)
        gate.set()
    merged = gw.store.merged()
    assert merged[running.shadow_request_id].shadow.status == "cancelled"
    assert merged[running.shadow_request_id].shadow.error_class == "shutdown"
    # A sample still waiting for its user's arm is written as it stands.
    assert merged[declined.shadow_request_id].decline_reason == "experiment_cap"
    assert merged[declined.shadow_request_id].primary is None
    assert not gw.runner.running


# -- what a sample records -----------------------------------------------------------


@pytest.mark.parametrize(("persist", "kept"), [(True, True), (False, False)])
async def test_text_is_kept_only_where_the_experiment_and_the_deployment_both_keep_it(
    persist, kept
):
    gw = await _gateway(
        None, _experiment(store_text=True), store=FakeResultStore(persist_text=persist)
    )
    try:
        fork = await gw.runner.capture(_capture())
        gw.runner.observe_log(fork, "req_1", _row())
        await gw.shadows_end()
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    if kept:
        assert json.loads(paired.prompt_text) == _MESSAGES
        assert (paired.primary.response_text, paired.shadow.response_text) == (
            "A answer",
            "B answer",
        )
    else:
        assert paired.prompt_text is None
        assert (paired.primary.response_text, paired.shadow.response_text) == (None, None)
    # Lengths and keyed hashes are always kept, so answers can be compared.
    assert (paired.primary.response_chars, paired.shadow.response_chars) == (8, 8)
    assert paired.primary.response_hash is not None
    assert paired.primary.response_hash != paired.shadow.response_hash


async def test_a_shadow_is_sent_at_the_lowest_priority_or_the_users_own():
    for priority in ("lowest", "faithful"):
        candidate = _candidate()
        gw = await _gateway(candidate, _experiment(priority=priority))
        try:
            await gw.runner.capture(_capture())
            await gw.shadows_end()
        finally:
            await gw.close()
        expected = (
            prefill_load.PRIORITY_ELEPHANT
            if priority == "lowest"
            else prefill_load.priority_for_prefill(prefill_load.estimate_prefill_tokens(_MESSAGES))
        )
        [paired] = gw.store.merged().values()
        assert paired.metadata == {"priority": priority, "upstream_priority": expected}
        assert candidate.calls[0]["context"][req_ctx.UPSTREAM_PRIORITY] == expected


async def test_a_model_target_names_the_route_it_picked_and_is_priced_at_its_price():
    pricing = {"prompt": "5.0", "completion": "10.0"}
    routes = [
        (
            Upstream(
                model_config(name, model="chat-b", pricing=pricing), text="B", usage=(1000, 500)
            ),
            1.0,
        )
        for name in ("one", "two")
    ]
    experiment = _experiment(variant=engine_variant(model="chat-b", route_id=None))
    gw = await gateway(
        experiments=(experiment,),
        extra_routes={"chat-b": routes},
        roles={"chat-b": "admin"},
        user_ctx=CALLER,
    )
    try:
        await gw.runner.capture(_capture())
        await gw.shadows_end()
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    assert paired.target_model == "chat-b"
    # A route the Admin API never named is named by its endpoint id.
    assert paired.target_route_id in ("chat-b:one", "chat-b:two")
    assert paired.shadow.endpoint_id == paired.target_route_id
    assert paired.shadow.served_model_id == "chat-b"
    # 1000 * 5 + 500 * 10 per million tokens: the target's price, not the source's.
    assert Decimal(str(paired.shadow.cost_usd)) == Decimal("0.01")


async def test_a_route_of_another_model_is_named_and_priced_as_that_models_route():
    pricing = {"prompt": "5.0", "completion": "10.0"}
    main = Upstream(model_config("main", model="chat-b"), text="B main")
    lab = Upstream(
        model_config("lab", model="chat-b", pricing=pricing), text="B", usage=(1000, 500)
    )
    experiment = _experiment(variant=engine_variant(model="chat-b", route_id="chat-b:lab"))
    gw = await gateway(
        experiments=(experiment,),
        # chat-b's weight-0 route; a model with no weighted route is not published.
        extra_routes={"chat-b": [(main, 1.0), (lab, 0.0)]},
        roles={"chat-b": "admin"},
        user_ctx=CALLER,
    )
    try:
        await gw.runner.capture(_capture())
        await gw.shadows_end()
    finally:
        await gw.close()
    assert (len(lab.calls), len(main.calls)) == (1, 0)
    [paired] = gw.store.merged().values()
    assert (paired.target_mode, paired.target_model) == ("route", "chat-b")
    assert paired.shadow.endpoint_id == "chat-b:lab"
    assert paired.shadow.served_model_id == "chat-b"
    assert Decimal(str(paired.shadow.cost_usd)) == Decimal("0.01")


async def test_a_batch_item_is_sampled_only_where_its_experiment_takes_batch_items():
    batch = BatchAttribution(batch_id="batch_1", item_id=3, attempt=1)
    gw = await _gateway()
    try:
        assert await gw.runner.capture(_capture(batch=batch)) is None
    finally:
        await gw.close()
    candidate = _candidate()
    # Batch work runs on the gateway's own servers, as the user's item does.
    prod = Upstream(
        model_config("prod", base_url="http://10.0.0.9:8000/v1", deployment_type="self_hosted"),
        text="A answer",
    )
    gw = await _gateway(candidate, _experiment(filters=ExperimentFilters(source="any")), prod=prod)
    try:
        assert await gw.runner.capture(_capture({"stream": True}, batch=batch)) is not None
        await gw.shadows_end()
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    # A batch item never streams, whatever its body says.
    assert (paired.request_source, paired.stream) == ("batch", False)
    assert paired.shadow.status == "ok"


async def test_a_batch_items_shadow_runs_when_its_model_takes_batch_work_on_a_lab_route():
    from routing.routers import FixedRouter
    from serving.config.batch_routes import BatchRouteResolver
    from serving.config.lab_machines import LabMachine, LabMachineResolver, LabMachinesDocument

    batch = BatchAttribution(batch_id="batch_1", item_id=3, attempt=1)
    candidate = _candidate()
    # The model's one batch route is a lab route, and its machine is switched on.
    prod = Upstream(
        model_config(
            "prod",
            base_url="http://10.0.0.9:8000/v1",
            route_metadata={"lab_machine": "box-a"},
        ),
        text="A answer",
    )
    switches = LabMachineResolver(store=None)
    switches.set_document(
        LabMachinesDocument(enabled=True, machines={"box-a": LabMachine(enabled=True)})
    )
    router = FixedRouter()
    router.batch_route_resolver = BatchRouteResolver(store=None, lab_machines=switches)
    gw = await _gateway(
        candidate,
        _experiment(filters=ExperimentFilters(source="any")),
        prod=prod,
        router=router,
    )
    try:
        assert await gw.runner.capture(_capture({"stream": True}, batch=batch)) is not None
        await gw.shadows_end()
    finally:
        await gw.close()
    [paired] = gw.store.merged().values()
    assert paired.request_source == "batch"
    # The shadow reaches its target rather than failing the item's batch range.
    assert paired.shadow.status == "ok", paired.shadow


async def test_whether_a_request_streams_upstream_is_read_as_its_execution_decides():
    gw = await _gateway(settings=FakeSettings(force_chat_completions_streaming=False))
    runner = gw.runner
    plain = SimpleNamespace(
        adapters=[(SimpleNamespace(config=SimpleNamespace(admission=None)), 1.0)]
    )
    gated = SimpleNamespace(
        adapters=[(SimpleNamespace(config=SimpleNamespace(admission=object())), 1.0)]
    )
    batch = BatchAttribution(batch_id="b", item_id=1, attempt=1)
    try:
        assert not await runner._streams_upstream(_capture(batch=batch), plain, True, {})
        assert await runner._streams_upstream(_capture(), plain, True, {})
        assert not await runner._streams_upstream(_capture(surface="responses"), gated, False, {})
        assert not await runner._streams_upstream(_capture(), plain, False, {})
        # An admission process answers streams only, unless a JSON format is asked for.
        assert await runner._streams_upstream(_capture(), gated, False, {})
        json_format = {"response_format": {"type": "json_object"}}
        assert not await runner._streams_upstream(_capture(), gated, False, json_format)
        runner._settings.values["force_chat_completions_streaming"] = True
        assert await runner._streams_upstream(_capture(), plain, False, {})
    finally:
        await gw.close()


def test_a_sample_waits_for_its_users_arm_as_long_as_the_users_request_may_run(monkeypatch):
    monkeypatch.setattr(runner_module, "longest_request_seconds", lambda: 7200.0)
    assert runner_module.primary_wait_seconds() == 7260.0
    # A batch item's attempt may run an hour.
    monkeypatch.setattr(runner_module, "longest_request_seconds", lambda: 100.0)
    assert runner_module.primary_wait_seconds() == 3660.0
    monkeypatch.setattr(runner_module, "longest_request_seconds", lambda: None)
    assert runner_module.primary_wait_seconds() == 6 * 3600.0 + 60.0


async def test_the_refresh_reads_spend_only_for_running_experiments():
    store = FakeResultStore()
    store.spend = {
        EXPERIMENT_ID: DailySpend(cost_usd=Decimal("1"), copied=1),
        "stopped-one": DailySpend(cost_usd=Decimal("2"), copied=2),
    }
    stopped = _experiment(experiment_id="stopped-one", state="stopped")
    gw = await _gateway(None, _experiment(), stopped, store=store)
    try:
        await gw.runner.refresh_spend()
        assert gw.runner._usage.spent(EXPERIMENT_ID) == (Decimal("1"), 1)
        assert gw.runner._usage.spent("stopped-one") == (Decimal("0"), 0)
        assert gw.runner._wanted()
        gw.runner._settings.values[EXPERIMENTS_ENABLED_KEY] = False
        assert not gw.runner._wanted()
    finally:
        await gw.close()
