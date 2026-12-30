"""The Nimbus router asks for a lease before dispatching to a local engine.

A real shared FixedRouter holds a fake leased engine and a cloud route.
The engine adapter records the admission information for each request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from routing.backends import FixedCloudBackend
from routing.dependencies import RouterBuildDependencies
from routing.endpoint_health import _CircuitState
from routing.nimbus import (
    OFFLOAD_UNSUPPORTED_LOCAL,
    NimbusRouter,
    NimbusRoutingError,
    cloud_ttft_ms,
    unsupported_locally,
)
from routing.prefill_load import estimate_prefill_tokens
from routing.protocols import RoutingRequestOptions
from routing.routers import (
    AllCircuitsOpenError,
    FixedRouter,
    RoutingObservation,
    UnsupportedInputModalityError,
)
from routing.strategies import build_router, validate_router_config
from serving.adapters import attempt_context
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.upstream_limiter import (
    EngineDeclined,
    UpstreamConcurrencyLimiter,
    reset_upstream_limiter,
)
from serving.utils.logging import JsonFormatter, PlainFormatter
from tests.fixtures.routewise import _warm_envelope

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

MODEL = "m"
MESSAGES = [{"role": "user", "content": "hi"}]
#: Estimated at about 2500 prompt tokens.
LONG_MESSAGES = [{"role": "user", "content": "x" * 10_000}]
PROCESS_ID = f"{MODEL}:local-18000"
CLOUD_ID = f"{MODEL}:cloud-api"
CLOUD_URL = "https://cloud.example/v1"
#: The cloud answers in 400 ms plus 0.1 ms per prompt token.
CLOUD_TTFT = {"fixed_ms": 400, "per_input_token_ms": 0.1}
#: A ``json_schema`` format's spec, with the name and schema the engine needs.
JSON_SCHEMA = {"name": "answer", "schema": {"type": "object"}}


class _Process(BaseAdapter):
    """Simulate a leased engine response, an admission decline or an upstream error."""

    def __init__(
        self,
        *,
        answer_with: BaseException | None = None,
        port: int = 18000,
        base_url: str | None = None,
        admission: str | None = "nimbus",
        **config: Any,
    ) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider=f"process-{port}",
                base_url=base_url or f"http://localhost:{port}/v1",
                endpoint_id=f"{MODEL}:local-{port}",
                context_length=8192,
                admission=admission,
                deployment_type="self_hosted",
                admission_lease_socket=f"/run/nimbus/{port}.sock" if admission else None,
                **config,
            )
        )
        self.answer_with = answer_with
        self.told: list[Any] = []

    @property
    def calls(self) -> int:
        return len(self.told)

    def _asked(self) -> None:
        self.told.append(attempt_context.get_attempt_state().admission_terms)
        if self.answer_with is not None:
            raise self.answer_with

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        self._asked()
        return self.format_response(content="engine", model=MODEL)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        self._asked()
        yield _chunk({"content": "engine"})
        yield _chunk({}, finish_reason="stop")


class _Cloud(BaseAdapter):
    """The model's cloud route."""

    def __init__(
        self, *, endpoint_id: str = CLOUD_ID, fail_with: BaseException | None = None, **config: Any
    ) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider="cloud",
                base_url=CLOUD_URL,
                endpoint_id=endpoint_id,
                context_length=8192,
                **config,
            )
        )
        self.fail_with = fail_with
        self.calls = 0
        self.told: list[Any] = []

    def _asked(self) -> None:
        self.calls += 1
        self.told.append(attempt_context.get_attempt_state().admission_terms)
        if self.fail_with is not None:
            raise self.fail_with

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        self._asked()
        return self.format_response(content="cloud", model=MODEL)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        self._asked()
        yield _chunk({"content": "cloud"})
        yield _chunk({}, finish_reason="stop")


class _ServerError(Exception):
    """An upstream's 500."""

    status = 500


class _Refusal(Exception):
    """An upstream's 400."""

    status = 400


def _declined(decision: str = "declined_at_cutoff") -> EngineDeclined:
    return EngineDeclined(decision, ttft_left_ms=420.0, engine_request_id="r7")


def _chunk(delta: dict[str, str], finish_reason: str | None = None) -> dict[str, Any]:
    return {
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def _fixed(*adapters: BaseAdapter) -> FixedRouter:
    fixed = FixedRouter()
    fixed.register_route(MODEL, [(adapter, 1.0) for adapter in adapters])
    return fixed


async def _nimbus(*adapters: BaseAdapter, **params: Any) -> NimbusRouter:
    router = build_router("nimbus", {"cloud_ttft": CLOUD_TTFT, **params})
    assert isinstance(router, NimbusRouter)
    router.attach_route_table(_fixed(*adapters), model_scope={MODEL})
    await router.start()
    return router


@pytest.fixture(autouse=True)
def _limiter():
    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=8, max_limit=8, acquire_timeout=10.0)
    )
    yield
    reset_upstream_limiter()


async def _stream(router: NimbusRouter, messages=MESSAGES, **params: Any) -> list[Any]:
    return [chunk async for chunk in router.stream_chat_completion(MODEL, messages, **params)]


def _content(chunks: list[Any]) -> str:
    text = ""
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        for choice in chunk.get("choices") or []:
            text += (choice.get("delta") or {}).get("content") or ""
    return text


def _routing(chunks: list[Any]) -> dict[str, Any]:
    """Merge a stream's routing frames as the serving layer does."""
    merged: dict[str, Any] = {}
    for chunk in chunks:
        if not isinstance(chunk, dict):
            continue
        routing = chunk.get("_routing")
        if not isinstance(routing, dict):
            continue
        merged = dict(routing) if routing.get("fallback") else {**merged, **routing}
    return merged


def _availability(router: NimbusRouter, endpoint_id: str) -> float:
    return float(router.get_provider_status().get(endpoint_id, {}).get("availability", 1.0))


# ------------------------------------------------------------ parameters


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"cloud_ttft": {"fixed_ms": -1, "per_input_token_ms": 0}},
        {"cloud_ttft": CLOUD_TTFT, "cloud_max_input_tokens": 0},
        {"cloud_ttft": CLOUD_TTFT, "engine_queue_limit": 1},
        {"cloud_ttft": CLOUD_TTFT, "routewise": {"typo": 1}},
    ],
)
def test_nimbus_params_refuse_what_they_cannot_mean(params):
    with pytest.raises(ValidationError):
        validate_router_config("nimbus", params)


@pytest.mark.parametrize(
    ("params", "what"),
    [
        ({}, None),
        ({"response_format": {"type": "text"}}, None),
        ({"tool_choice": "auto", "tools": [{}]}, None),
        ({"tool_choice": "none"}, None),
        # A JSON format is the route's to take (admission_json_formats).
        ({"response_format": {"type": "json_object"}}, None),
        ({"response_format": {"type": "json_schema", "json_schema": JSON_SCHEMA}}, None),
        # A schema without the name and schema the engine needs, and any other
        # format, no route of the process takes.
        ({"response_format": {"type": "json_schema", "json_schema": {}}}, "response_format"),
        ({"response_format": {"type": "structural_tag"}}, "response_format"),
        ({"tool_choice": "required"}, "tool_choice"),
        ({"tool_choice": {"type": "function", "function": {"name": "f"}}}, "tool_choice"),
        ({"parallel_tool_calls": False}, None),
        ({"tools": [], "parallel_tool_calls": False}, None),
        ({"tools": [{}], "tool_choice": "none", "parallel_tool_calls": False}, None),
        ({"tools": [{}], "parallel_tool_calls": True}, None),
        ({"tools": [{}], "parallel_tool_calls": False}, "parallel_tool_calls"),
        ({"functions": [{}]}, "functions"),
    ],
)
def test_what_the_process_cannot_serve_as_asked(params, what):
    assert unsupported_locally(params) == what


# ---------------------------------------------------------------- routes


async def test_a_model_needs_a_declared_route_and_a_cloud_route():
    with pytest.raises(NimbusRoutingError, match="declares admission"):
        await _nimbus(_Cloud())
    with pytest.raises(NimbusRoutingError, match="cloud route"):
        await _nimbus(_Process())


async def test_a_nimbus_route_must_remain_self_hosted():
    process = _Process()
    process.config.deployment_type = "provider_api"
    with pytest.raises(NimbusRoutingError, match="set deployment_type: self_hosted"):
        await _nimbus(process, _Cloud())


async def test_a_bare_engine_beside_the_process_is_refused():
    # Both a second route to the same engine and another unleased engine bypass admission.
    with pytest.raises(NimbusRoutingError, match="without declaring"):
        await _nimbus(_Process(), _Process(admission=None), _Cloud())
    with pytest.raises(NimbusRoutingError, match="self-hosted and declares no admission"):
        await _nimbus(_Process(), _Process(admission=None, port=30000), _Cloud())


async def test_a_declared_route_serves_text_only():
    process = _Process(input_modalities=["text", "image"])
    with pytest.raises(NimbusRoutingError, match="other than text"):
        await _nimbus(process, _Cloud())


async def test_cloud_and_local_grants_keep_endpoint_ids_distinct_from_provider_labels():
    process = _Process()
    cloud = _Cloud(endpoint_id=process.config.provider)
    cloud.config.provider = PROCESS_ID
    router = await _nimbus(process, cloud, routewise={})
    try:
        plan = router.surface_plan(MODEL, 10)
        assert plan.local == {PROCESS_ID}
        assert plan.cloud == {cloud.config.endpoint_id}
        routing = (await router.chat_completion(MODEL, MESSAGES))["_routing"]
        assert routing["endpoint_id"] == PROCESS_ID
        assert routing["nimbus"] == {"destination": "local"}
        probes = await router.cloud_routewise_router.run_probe_once(idle_only=False)
        assert [probe.endpoint_id for probe in probes] == [cloud.config.endpoint_id]
        assert process.calls == 1
    finally:
        await router.stop()


# -------------------------------------------------------------- requests


async def test_the_process_is_given_the_cloud_line_to_count_at_its_own_tokens():
    # The time is the line at this gateway's byte estimate of the prompt. The
    # process counts the prompt exactly and takes the deadline from that count,
    # so it is given the line too, and its cutoff does not move with the estimate.
    process = _Process()
    router = await _nimbus(process, _Cloud())

    await _stream(router, LONG_MESSAGES)

    [terms] = process.told
    line = (terms.remote_ttft_fixed_ms, terms.remote_ttft_per_token_ms)
    assert line == (CLOUD_TTFT["fixed_ms"], CLOUD_TTFT["per_input_token_ms"])
    estimate = estimate_prefill_tokens(LONG_MESSAGES)
    assert terms.prompt_tokens == estimate
    assert terms.remote_ttft_ms == pytest.approx(line[0] + line[1] * estimate)
    # Code and tool JSON run well under four bytes a token: at the process's
    # count, the line gives the provider's time, which the estimate's does not.
    exact = int(estimate * 1.3)
    assert line[0] + line[1] * exact == pytest.approx(
        cloud_ttft_ms(router.params.cloud_ttft, exact)
    )
    assert cloud_ttft_ms(router.params.cloud_ttft, exact) - terms.remote_ttft_ms > 70


@pytest.mark.parametrize("mode", ["stream", "chat"])
@pytest.mark.parametrize(
    "params", [{}, {"routewise": None}, {"routewise": {}}], ids=["default", "null", "routewise"]
)
async def test_a_declined_request_goes_to_the_cloud_once(mode, params):
    process, cloud = _Process(answer_with=_declined()), _Cloud()
    router = await _nimbus(process, cloud, **params)

    if mode == "stream":
        chunks = await _stream(router)
        content, routing = _content(chunks), _routing(chunks)
    else:
        resp = await router.chat_completion(MODEL, MESSAGES)
        content, routing = resp["choices"][0]["message"]["content"], resp["_routing"]

    assert content == "cloud"
    if params.get("routewise") is None:
        assert not router.uses_cloud_routewise
        assert router.cloud_routewise_router is None
        assert isinstance(router._cloud, FixedCloudBackend)
        assert "routewise" not in routing
    else:
        assert router.uses_cloud_routewise
        assert router.cloud_routewise_router is not None
        assert routing["routewise"]
    assert routing["offload"] == "declined_at_cutoff"
    assert routing["nimbus"] == {"destination": "remote"}
    # Nothing reached the engine: no failed attempt, and nothing against the route.
    assert not routing.get("failed_attempts")
    assert _availability(router, PROCESS_ID) == 1.0
    assert (process.calls, cloud.calls) == (1, 1)
    # The cloud route is told nothing about admission.
    assert cloud.told == [None]
    assert await router.start() is False
    assert await router.stop() is True
    assert await router.stop() is False


@pytest.mark.parametrize("mode", ["stream", "chat"])
@pytest.mark.parametrize("offloaded", [False, True], ids=["local", "offloaded"])
@pytest.mark.parametrize("params", [{}, {"routewise": {}}], ids=["fixed", "routewise"])
async def test_a_request_never_scans_the_catalog(mode, offloaded, params, monkeypatch):
    process = _Process(answer_with=_declined() if offloaded else None)
    cloud = _Cloud()
    table = _fixed(process, cloud)
    router = build_router("nimbus", {"cloud_ttft": CLOUD_TTFT, **params})
    router.attach_route_table(table, model_scope={MODEL})
    await router.start()
    scans = []
    scan = table._effective_routes_locked
    monkeypatch.setattr(
        table, "_effective_routes_locked", lambda **kwargs: scans.append(1) or scan(**kwargs)
    )

    try:
        if mode == "stream":
            await _stream(router)
        else:
            await router.chat_completion(MODEL, MESSAGES)
    finally:
        await router.stop()

    assert (process.calls, cloud.calls) == (1, int(offloaded))
    assert len(scans) == 0


@pytest.mark.parametrize("mode", ["stream", "chat"])
@pytest.mark.parametrize("fail_primary", [False, True], ids=["primary", "fallback"])
async def test_fixed_cloud_preserves_local_gpu_affinity(mode, fail_primary, monkeypatch):
    monkeypatch.setattr("routing.routers.AFFINITY_ENABLED", True)
    gpu_a, gpu_b = _Process(), _Process(port=18001)
    primary = _Cloud(fail_with=_ServerError("cloud down") if fail_primary else None)
    backup = _Cloud(endpoint_id="cloud-backup")
    table = _fixed(gpu_a, gpu_b, primary, backup)
    router = build_router("nimbus", {"cloud_ttft": CLOUD_TTFT})
    router.attach_route_table(table, model_scope={MODEL})
    await router.start()
    try:
        first = await router.chat_completion(
            MODEL,
            MESSAGES,
            routing_options=RoutingRequestOptions(
                preferred_endpoint_id=PROCESS_ID,
                affinity_key="caller",
            ),
        )
        assert first["_routing"]["endpoint_id"] == PROCESS_ID
        pin = table._affinity["caller", MODEL]
        gpu_a.answer_with = _declined()
        options = RoutingRequestOptions(preferred_endpoint_id=CLOUD_ID, affinity_key="caller")
        if mode == "stream":
            routing = _routing(await _stream(router, routing_options=options))
        else:
            routing = (await router.chat_completion(MODEL, MESSAGES, routing_options=options))[
                "_routing"
            ]
        assert routing["endpoint_id"] == ("cloud-backup" if fail_primary else CLOUD_ID)
        assert routing["offload"] == "declined_at_cutoff"
        assert "routewise" not in routing
        assert (gpu_a.calls, gpu_b.calls, primary.calls, backup.calls) == (
            2,
            0,
            1,
            int(fail_primary),
        )
        # A lucky draw on the next turn must not hide a lost pin.
        assert table._affinity["caller", MODEL] is pin
        gpu_a.answer_with = None
        again = await router.chat_completion(
            MODEL, MESSAGES, routing_options=RoutingRequestOptions(affinity_key="caller")
        )
        assert again["_routing"]["endpoint_id"] == PROCESS_ID
        assert (gpu_a.calls, gpu_b.calls) == (3, 0)
    finally:
        await router.stop()


@pytest.mark.parametrize("mode", ["stream", "chat"])
async def test_a_failing_engine_loses_the_callers_pin(mode, monkeypatch):
    monkeypatch.setattr("routing.routers.AFFINITY_ENABLED", True)
    process = _Process(answer_with=_ServerError("engine down"))
    router = await _nimbus(process, _Cloud())
    options = RoutingRequestOptions(affinity_key="caller")

    if mode == "stream":
        routing = _routing(await _stream(router, routing_options=options))
    else:
        routing = (await router.chat_completion(MODEL, MESSAGES, routing_options=options))[
            "_routing"
        ]

    assert process.calls == 1
    assert routing["endpoint_id"] == CLOUD_ID
    assert ("caller", MODEL) not in router._fixed._affinity


@pytest.mark.parametrize("cancel", [False, True])
async def test_partial_cloud_start_retires_tasks_and_can_retry(monkeypatch, cancel):
    router = build_router(
        "nimbus",
        {
            "cloud_ttft": CLOUD_TTFT,
            "routewise": {
                "routewise_probe_enabled": True,
            },
        },
    )
    router.attach_route_table(_fixed(_Process(), _Cloud()), model_scope={MODEL})
    inner = router.cloud_routewise_router
    refresh = inner.refresh_probe_task
    started = asyncio.Event()
    tasks = []
    failure = RuntimeError("probe startup failed")

    async def idle_quota_loop():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return

    async def fail_after_probe_start():
        await refresh()
        tasks.extend([inner._quota_refresh_task, inner._probe_task])
        started.set()
        if cancel:
            await asyncio.Event().wait()
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(inner, "_quota_sources", lambda: {object()})
        patch.setattr(inner, "_refresh_quota_snapshots_loop", idle_quota_loop)
        patch.setattr(inner, "refresh_probe_task", fail_after_probe_start)
        startup = asyncio.create_task(router.start())
        await started.wait()
        if cancel:
            startup.cancel()
            with pytest.raises(asyncio.CancelledError):
                await startup
        else:
            with pytest.raises(RuntimeError) as caught:
                await startup
            assert caught.value is failure

    assert all(task is not None and task.done() for task in tasks)
    assert inner._probe_task is inner._quota_refresh_task is None
    assert await router.stop() is False
    assert await router.start()
    assert await router.stop()


@pytest.mark.parametrize("mode", ["stream", "chat"])
async def test_routewise_offload_keeps_caller_scope_modalities_and_key_access(mode, monkeypatch):
    process = _Process()
    image = _Cloud(input_modalities=["text", "image"], pricing={"prompt": "10", "completion": "10"})
    text = _Cloud(endpoint_id="text")
    outside = _Cloud(endpoint_id="outside", input_modalities=["text", "image"])
    unavailable = _Cloud(endpoint_id="unavailable", input_modalities=["text", "image"])
    monkeypatch.setattr(unavailable, "has_capacity_for_role", lambda role: False, raising=False)
    router = await _nimbus(
        process,
        image,
        text,
        outside,
        unavailable,
        routewise={"budget_alpha": 0, "random_seed": 0},
    )
    options = RoutingRequestOptions(
        required_modalities=frozenset({"image"}),
        endpoint_scope=frozenset({CLOUD_ID, "text", "unavailable"}),
    )
    try:
        if mode == "stream":
            result = _routing(await _stream(router, routing_options=options))
        else:
            result = (await router.chat_completion(MODEL, MESSAGES, routing_options=options))[
                "_routing"
            ]
        assert result["endpoint_id"] == CLOUD_ID
        assert result["routewise"]
        assert [adapter.calls for adapter in (process, image, text, outside, unavailable)] == [
            0,
            1,
            0,
            0,
            0,
        ]
    finally:
        await router.stop()


@pytest.mark.parametrize("mode", ["stream", "chat"])
async def test_media_no_enabled_route_accepts_is_the_requests_problem_not_an_outage(mode):
    """An image request whose only image route is at weight 0, as ``router: fixed`` answers it.

    The local step refuses the media in its own range and the cloud step finds no
    enabled route to ask, so the pools alone would say "no admissible route", a
    503 a client retries (issue #2061).
    """
    process = _Process()
    text = _Cloud(endpoint_id="text")
    image = _Cloud(input_modalities=["text", "image"])
    fixed = FixedRouter()
    fixed.register_route(MODEL, [(process, 1.0), (text, 1.0), (image, 0.0)])
    router = build_router(
        "nimbus", {"cloud_ttft": CLOUD_TTFT, "routewise": {"budget_alpha": 0, "random_seed": 0}}
    )
    assert isinstance(router, NimbusRouter)
    router.attach_route_table(fixed, model_scope={MODEL})
    await router.start()
    image_only = RoutingRequestOptions(required_modalities=frozenset({"image"}))
    try:
        with pytest.raises(UnsupportedInputModalityError) as raised:
            if mode == "stream":
                await _stream(router, routing_options=image_only)
            else:
                await router.chat_completion(MODEL, MESSAGES, routing_options=image_only)
        assert (raised.value.model_id, raised.value.modalities) == (MODEL, frozenset({"image"}))
        assert (process.calls, text.calls, image.calls) == (0, 0, 0)

        # A caller that imposed a range is told what the pools refused it with.
        scoped = replace(image_only, endpoint_scope=frozenset({PROCESS_ID, "text"}))
        with pytest.raises(AllCircuitsOpenError):
            await router.chat_completion(MODEL, MESSAGES, routing_options=scoped)

        # Enabled but with its circuit open, the image route may come back: 503.
        fixed.register_route(MODEL, [(process, 1.0), (text, 1.0), (image, 1.0)])
        router.refresh_route_table()
        registry = fixed.endpoint_health_registry
        registry.ensure(CLOUD_ID)
        registry._circuits[CLOUD_ID].state = _CircuitState.OPEN
        registry._circuits[CLOUD_ID].last_opened = time.perf_counter()
        with pytest.raises(AllCircuitsOpenError):
            await router.chat_completion(MODEL, MESSAGES, routing_options=image_only)
        assert image.calls == 0
    finally:
        await router.stop()


async def test_declined_requests_use_cloud_resource_pools_before_paid_fallback():
    process = _Process(answer_with=_declined())
    concurrency = _Cloud(endpoint_id="slots", provider_type="concurrency", concurrency={"limit": 1})
    quota = _Cloud(
        endpoint_id="quota",
        provider_type="quota",
        quota={"limit": 1},
        quota_source={"provider": "example", "usage_label": "Requests", "unit": "requests"},
        route_metadata={"local_quota_fallback": True},
    )
    paid = _Cloud(pricing={"prompt": "10", "completion": "10"})
    router = await _nimbus(process, paid, quota, concurrency, routewise={"budget_alpha": 0})
    inner = router.cloud_routewise_router
    _warm_envelope(inner, model_id=MODEL, lower=1e-9, upper=1e-6)
    (slots,) = inner.concurrency_pools.values()
    (allowance,) = inner.quota_pools.values()
    try:
        assert (await router.chat_completion(MODEL, MESSAGES))["_routing"]["endpoint_id"] == "slots"
        assert slots.try_acquire()  # Occupy the released slot for the next requests.
        assert (await router.chat_completion(MODEL, MESSAGES))["_routing"]["endpoint_id"] == "quota"
        assert allowance.remaining == 0
        assert (await router.chat_completion(MODEL, MESSAGES))["_routing"][
            "endpoint_id"
        ] == CLOUD_ID
        assert (process.calls, concurrency.calls, quota.calls, paid.calls) == (3, 1, 1, 1)
    finally:
        slots.release()
        await router.stop()


@pytest.mark.parametrize("params", [{}, {"routewise": {}}], ids=["fixed", "routewise"])
def test_observations_reach_the_owner_of_each_endpoint(monkeypatch, params):
    fixed = _fixed(_Process(), _Cloud())
    router = build_router(
        "nimbus",
        {"cloud_ttft": CLOUD_TTFT, **params},
        dependencies=RouterBuildDependencies(health_registry=fixed.endpoint_health_registry),
    )
    assert router.cloud_routewise_router is None
    router.attach_route_table(fixed, model_scope={MODEL})
    inner = router.cloud_routewise_router
    seen = []
    monkeypatch.setattr(fixed, "record_observation", seen.append)
    for endpoint in (PROCESS_ID, CLOUD_ID):
        router.record_observation(
            RoutingObservation(
                model_id=MODEL,
                endpoint_id=endpoint,
                ttft_ms=20,
                total_latency_ms=50,
                token_count=2,
                success=True,
            )
        )
    if "routewise" in params:
        assert inner._health_registry is fixed.endpoint_health_registry
        assert [obs.endpoint_id for obs in seen] == [PROCESS_ID]
        assert inner._latency_profiles[CLOUD_ID].sample_count(time.time()) == 1
    else:
        assert inner is None
        assert [obs.endpoint_id for obs in seen] == [PROCESS_ID, CLOUD_ID]


def _printed(caplog: pytest.LogCaptureFixture, event: str) -> tuple[str, dict[str, Any]]:
    """The one *event* logged, as each formatter writes it.

    The formatters print an allowlist of fields and drop the rest without a
    word, so a field is recorded only if it is read here, off the line.
    """
    (record,) = [r for r in caplog.records if r.getMessage() == event]
    return PlainFormatter(fmt="%(message)s").format(record), json.loads(
        JsonFormatter().format(record)
    )


def _assert_printed(printed: tuple[str, dict[str, Any]], fields: dict[str, Any]) -> None:
    plain, as_json = printed
    for key, value in fields.items():
        assert as_json[key] == value, key
        assert f"{key}={json.dumps(value)}" in plain, key


async def test_a_decline_is_logged_with_what_ties_it_to_both_sides_records(caplog):
    process, cloud = _Process(answer_with=_declined()), _Cloud()
    router = await _nimbus(process, cloud)

    with caplog.at_level(logging.INFO, logger="routing.nimbus"):
        await _stream(router, LONG_MESSAGES, request_id="req-1")

    _assert_printed(
        _printed(caplog, "route_offload"),
        {
            "reason": "declined_at_cutoff",
            "router": "nimbus",
            "model_id": MODEL,
            # This gateway's id and the process's own: the line joins the two records.
            "request_id": "req-1",
            "engine_request_id": "r7",
            "ttft_left_ms": 420.0,
            "estimated_prompt_tokens": estimate_prefill_tokens(LONG_MESSAGES),
        },
    )


@pytest.mark.parametrize("mode", ["stream", "chat"])
async def test_disabled_cloud_is_unavailable_until_restored(mode, monkeypatch):
    process, cloud = _Process(answer_with=_declined()), _Cloud()
    table = _fixed(process, cloud)
    router = build_router("nimbus", {"cloud_ttft": CLOUD_TTFT})
    router.attach_route_table(table, model_scope={MODEL})
    await router.start()

    def set_cloud_weight(weight):
        table.register_route(MODEL, [(process, 1), (cloud, weight)])
        router.refresh_route_table()

    async def request():
        if mode == "stream":
            return _routing(await _stream(router))
        return (await router.chat_completion(MODEL, MESSAGES))["_routing"]

    try:
        set_cloud_weight(0)
        with pytest.raises(AllCircuitsOpenError, match="declined_at_cutoff"):
            await request()
        assert math.isinf(process.told[-1].remote_ttft_ms)
        assert cloud.calls == 0

        set_cloud_weight(1)
        local_error = _ServerError("engine failed")
        process.answer_with = local_error
        asked = process._asked

        def disable_cloud_during_admission():
            set_cloud_weight(0)
            asked()

        with monkeypatch.context() as patch:
            patch.setattr(process, "_asked", disable_cloud_during_admission)
            with pytest.raises(_ServerError) as caught:
                await request()
        assert caught.value is local_error
        assert math.isfinite(process.told[-1].remote_ttft_ms)
        assert cloud.calls == 0

        set_cloud_weight(1)
        process.answer_with = _declined()
        assert (await request())["endpoint_id"] == CLOUD_ID
        assert cloud.calls == 1
    finally:
        await router.stop()


@pytest.mark.parametrize("mode", ["stream", "chat"])
async def test_the_cloud_failing_after_a_decline_is_the_callers_answer(mode):
    process = _Process(answer_with=_declined())
    cloud = _Cloud(fail_with=_ServerError("cloud down"))
    router = await _nimbus(process, cloud, routewise={})

    with pytest.raises(_ServerError) as caught:
        if mode == "stream":
            await _stream(router)
        else:
            await router.chat_completion(MODEL, MESSAGES)

    # Never back to the engine that declined it.
    assert (process.calls, cloud.calls) == (1, 1)
    routing = caught.value._routing
    assert routing["endpoint_id"] == CLOUD_ID
    assert [attempt["endpoint_id"] for attempt in routing["failed_attempts"]] == [CLOUD_ID]
    assert routing["routewise"]
    await router.stop()


@pytest.mark.parametrize("mode", ["stream", "chat"])
async def test_a_request_no_cloud_route_takes_is_told_so_and_ends_503_shaped(mode):
    # Over the cloud's input limit: the process is told there is no cloud time at
    # all, and a request it declines anyway has nowhere to go.
    process, cloud = _Process(answer_with=_declined("declined_at_arrival")), _Cloud()
    router = await _nimbus(process, cloud, cloud_max_input_tokens=1000)

    with pytest.raises(AllCircuitsOpenError, match="declined_at_arrival") as caught:
        if mode == "stream":
            await _stream(router, LONG_MESSAGES)
        else:
            await router.chat_completion(MODEL, LONG_MESSAGES)

    [terms] = process.told
    assert math.isinf(terms.remote_ttft_ms)
    assert cloud.calls == 0
    # The decline is the cause, never the answer: it carries no status to give.
    assert not isinstance(caught.value, EngineDeclined)
    assert isinstance(caught.value.__cause__, EngineDeclined)


async def test_a_request_the_process_keeps_when_the_cloud_cannot_take_it_is_served():
    process, cloud = _Process(), _Cloud()
    router = await _nimbus(process, cloud, cloud_max_input_tokens=1000)

    chunks = await _stream(router, LONG_MESSAGES)

    assert _content(chunks) == "engine"
    assert _routing(chunks)["nimbus"] == {"destination": "local"}
    assert math.isinf(process.told[0].remote_ttft_ms)


@pytest.mark.parametrize("mode", ["stream", "chat"])
async def test_failed_attempts_are_listed_in_the_order_they_ran(mode):
    process = _Process(answer_with=_ServerError("engine down"))
    first = _Cloud(endpoint_id=f"{MODEL}:cloud-1", fail_with=_ServerError("cloud down"))
    router = await _nimbus(process, first, _Cloud(endpoint_id=f"{MODEL}:cloud-2"))
    # The draw always lands on the failing cloud route first.
    router._fixed._weighted_draw = lambda model_id, pool, **_: pool[0][0]

    if mode == "stream":
        routing = _routing(await _stream(router))
    else:
        routing = (await router.chat_completion(MODEL, MESSAGES))["_routing"]

    # The log names the first entry as the failure that started the fallback.
    assert [a["endpoint_id"] for a in routing["failed_attempts"]] == [
        PROCESS_ID,
        f"{MODEL}:cloud-1",
    ]


@pytest.mark.parametrize("mode", ["stream", "chat"])
@pytest.mark.parametrize("surfaced", ["local", "cloud"])
@pytest.mark.parametrize("cloud_router", ["fixed", "routewise"])
async def test_a_failed_request_lists_every_attempt_in_the_order_they_ran(
    mode, surfaced, cloud_router
):
    cloud_ids = [f"{MODEL}:cloud-1", f"{MODEL}:cloud-2"]
    # A refusal of the request itself is surfaced over an earlier server error.
    last = _ServerError("cloud down") if surfaced == "local" else _Refusal("bad request")
    errors = iter([_ServerError("cloud down"), last])
    clouds = [_Cloud(endpoint_id=endpoint) for endpoint in cloud_ids]
    ran = [PROCESS_ID]

    def fail(endpoint):
        ran.append(endpoint)
        raise next(errors)

    for cloud in clouds:
        cloud._asked = partial(fail, cloud.config.endpoint_id)
    router = await _nimbus(
        _Process(answer_with=_ServerError("engine down")),
        *clouds,
        routewise={} if cloud_router == "routewise" else None,
    )
    try:
        with pytest.raises(_ServerError if surfaced == "local" else _Refusal) as caught:
            if mode == "stream":
                await _stream(router)
            else:
                await router.chat_completion(MODEL, MESSAGES)
    finally:
        await router.stop()

    routing = caught.value._routing
    assert routing["endpoint_id"] == (PROCESS_ID if surfaced == "local" else ran[-1])
    assert len(ran) == 3
    assert [(a["endpoint_id"], a["backend"]) for a in routing["failed_attempts"]] == [
        (ran[0], "local"),
        (ran[1], "cloud"),
        (ran[2], "cloud"),
    ]


async def test_a_local_failure_before_output_goes_to_the_cloud_as_a_fallback():
    process, cloud = _Process(answer_with=_ServerError("engine down")), _Cloud()
    router = await _nimbus(process, cloud)

    chunks = await _stream(router)

    routing = _routing(chunks)
    assert _content(chunks) == "cloud"
    assert routing["fallback"] is True
    assert "offload" not in routing
    assert routing["nimbus"] == {"destination": "remote"}
    assert [a["endpoint_id"] for a in routing["failed_attempts"]] == [PROCESS_ID]


async def test_only_one_process_is_asked():
    # A second process would be asked later, with less of the budget left.
    first = _Process(answer_with=_declined())
    second = _Process(answer_with=_declined(), port=18001)
    cloud = _Cloud()
    router = await _nimbus(first, second, cloud)

    chunks = await _stream(router)

    assert _content(chunks) == "cloud"
    assert first.calls + second.calls == 1
    assert cloud.calls == 1


@pytest.mark.parametrize(
    "params",
    [
        {"response_format": {"type": "json_object"}},
        {"tools": [{"type": "function", "function": {"name": "f"}}], "tool_choice": "required"},
        {"tools": [{"type": "function", "function": {"name": "f"}}], "parallel_tool_calls": False},
    ],
)
async def test_what_the_process_cannot_serve_goes_straight_to_the_cloud(params):
    process, cloud = _Process(supports_tools=True), _Cloud()
    router = await _nimbus(process, cloud)

    chunks = await _stream(router, **params)

    assert _content(chunks) == "cloud"
    assert _routing(chunks)["offload"] == OFFLOAD_UNSUPPORTED_LOCAL
    assert _routing(chunks)["nimbus"] == {"destination": "remote"}
    assert process.calls == 0


async def test_serial_tool_flag_without_tools_stays_local():
    process, cloud = _Process(supports_tools=False), _Cloud()
    chunks = await _stream(await _nimbus(process, cloud), parallel_tool_calls=False)
    assert _content(chunks) == "engine"
    assert cloud.calls == 0


async def test_tools_go_to_a_process_whose_route_takes_them_and_past_one_that_does_not():
    tools = [{"type": "function", "function": {"name": "f"}}]

    reads, cloud = _Process(supports_tools=True), _Cloud()
    assert _content(await _stream(await _nimbus(reads, cloud), tools=tools)) == "engine"

    plain, cloud = _Process(supports_tools=False), _Cloud()
    chunks = await _stream(await _nimbus(plain, cloud), tools=tools)
    assert _content(chunks) == "cloud"
    assert _routing(chunks)["offload"] == OFFLOAD_UNSUPPORTED_LOCAL
    assert plain.calls == 0


@pytest.mark.parametrize(
    "form", [{"type": "json_object"}, {"type": "json_schema", "json_schema": JSON_SCHEMA}]
)
async def test_a_json_format_goes_to_a_process_that_passes_it_on_and_past_one_that_does_not(form):
    passes = _Process(admission_json_formats=True, supports_structured_output=True)
    chunks = await _stream(await _nimbus(passes, _Cloud()), response_format=form)
    assert _content(chunks) == "engine"

    # The process must pass the format on, and the adapter must send it one.
    for declared in ({"supports_structured_output": True}, {"admission_json_formats": True}):
        refuses, cloud = _Process(**declared), _Cloud()
        chunks = await _stream(await _nimbus(refuses, cloud), response_format=form)
        assert _content(chunks) == "cloud"
        assert _routing(chunks)["offload"] == OFFLOAD_UNSUPPORTED_LOCAL
        assert refuses.calls == 0


@pytest.mark.parametrize(
    ("routes", "local", "unsupported"),
    [
        # The filters run one after the other, so what is left takes both.
        (["both", "tools", "json"], ["both"], None),
        # The routes that take tools do not pass formats on.
        (["tools", "json"], [], "response_format"),
        # No route takes tools, so the format is never looked at.
        (["json"], [], "tools"),
    ],
)
async def test_tools_and_a_json_format_go_to_a_process_whose_route_takes_both(
    routes, local, unsupported
):
    declares = {
        "both": {
            "supports_tools": True,
            "admission_json_formats": True,
            "supports_structured_output": True,
        },
        "tools": {"supports_tools": True},
        "json": {"admission_json_formats": True, "supports_structured_output": True},
    }
    processes = {
        name: _Process(port=18001 + index, **declares[name]) for index, name in enumerate(routes)
    }
    router = await _nimbus(*processes.values(), _Cloud())
    asks = {
        "tools": [{"type": "function", "function": {"name": "f"}}],
        "response_format": {"type": "json_object"},
    }
    try:
        plan = router.surface_plan(MODEL, 10, asks=asks)
    finally:
        await router.stop()

    assert plan.local == {processes[name].config.endpoint_id for name in local}
    assert plan.unsupported == unsupported


async def test_a_pinned_request_is_dispatched_by_the_shared_router_as_pinned():
    process, cloud = _Process(), _Cloud()
    router = await _nimbus(process, cloud)

    resp = await router.chat_completion(
        MODEL, MESSAGES, routing_options=RoutingRequestOptions(pin_provider="cloud")
    )

    assert resp["choices"][0]["message"]["content"] == "cloud"
    assert "nimbus" not in resp["_routing"]
    assert process.calls == 0


@pytest.mark.parametrize("mode", ["stream", "chat"])
async def test_a_request_pinned_to_the_process_is_told_no_cloud_stands_behind_it(mode):
    process, cloud = _Process(), _Cloud()
    router = await _nimbus(process, cloud)
    pinned = RoutingRequestOptions(pin_provider="process-18000")

    if mode == "stream":
        chunks = [
            chunk
            async for chunk in router.stream_chat_completion(
                MODEL, MESSAGES, routing_options=pinned, session_id="s1", request_id="req-1"
            )
        ]
        assert _content(chunks) == "engine"
    else:
        resp = await router.chat_completion(
            MODEL, MESSAGES, routing_options=pinned, session_id="s1", request_id="req-1"
        )
        assert resp["choices"][0]["message"]["content"] == "engine"

    [terms] = process.told
    assert math.isinf(terms.remote_ttft_ms)
    assert (terms.session_id, terms.request_id) == ("s1", "req-1")
    assert cloud.calls == 0


@pytest.mark.parametrize("mode", ["stream", "chat"])
async def test_a_decline_where_the_caller_chose_the_endpoint_ends_503_shaped(mode):
    # No cloud step to go to: the decline is the end, and never the answer itself.
    process, cloud = _Process(answer_with=_declined("declined_at_arrival")), _Cloud()
    router = await _nimbus(process, cloud)
    pinned = RoutingRequestOptions(pin_provider="process-18000")

    with pytest.raises(AllCircuitsOpenError, match="declined_at_arrival") as caught:
        if mode == "stream":
            async for _ in router.stream_chat_completion(MODEL, MESSAGES, routing_options=pinned):
                pass
        else:
            await router.chat_completion(MODEL, MESSAGES, routing_options=pinned)

    assert isinstance(caught.value.__cause__, EngineDeclined)
    assert cloud.calls == 0


async def test_terminal_cloud_feedback_keeps_its_owner_after_route_removal(monkeypatch):
    process = _Process(answer_with=_declined())
    cloud = _Cloud(pricing={"prompt": "1", "completion": "2", "input_cache_reads": "0.1"})
    fixed = _fixed(process, cloud)
    router = build_router("nimbus", {"cloud_ttft": CLOUD_TTFT, "routewise": {}})
    router.attach_route_table(fixed, model_scope={MODEL})
    request_id = "cloud-request"
    response = await router.chat_completion(
        MODEL, MESSAGES, session_id="session", request_id=request_id
    )
    inner = router.cloud_routewise_router
    decision = response["_routing"]["routewise"]
    assert decision["final_endpoint"] == CLOUD_ID

    recorded: list[RoutingObservation] = []
    original_record = inner.record_observation

    def spy_record(obs: RoutingObservation) -> None:
        recorded.append(obs)
        original_record(obs)

    monkeypatch.setattr(inner, "record_observation", spy_record)

    fixed.register_route(MODEL, [(process, 1.0)])
    router.refresh_route_table()
    observation = RoutingObservation(
        model_id=MODEL,
        endpoint_id=CLOUD_ID,
        ttft_ms=10,
        total_latency_ms=20,
        token_count=2,
        prompt_tokens=10,
        completion_tokens=5,
        success=True,
        request_id=request_id,
        strategy_metadata={"routewise": decision},
    )
    router.record_observation(
        replace(
            observation, strategy_metadata={"routewise": {**decision, "request_id": "unrelated"}}
        )
    )
    router.record_observation(replace(observation, model_id="other-model"))
    assert recorded == []
    router.record_observation(observation)
    assert recorded == [observation]


async def test_surface_plan_filters_out_saturated_cloud_concurrency_routes():
    process = _Process()
    busy = _Cloud(
        endpoint_id=f"{MODEL}:busy-api",
        provider_type="concurrency",
        concurrency={"limit": 1},
    )
    spare = _Cloud(endpoint_id=f"{MODEL}:spare-api")
    router = await _nimbus(process, busy, spare, routewise={})
    inner = router.cloud_routewise_router
    pool = next(iter(inner.concurrency_pools.values()))
    assert pool.try_acquire()
    try:
        plan = router.surface_plan(MODEL, prompt_tokens=100)
        assert plan.cloud == frozenset({f"{MODEL}:spare-api"})
        assert math.isfinite(plan.terms.remote_ttft_ms)
    finally:
        pool.release()


async def test_concurrency_reservation_survives_disable_and_reenable_refresh():
    process = _Process()
    limited = _Cloud(
        endpoint_id=f"{MODEL}:limited-api",
        provider_type="concurrency",
        concurrency={"limit": 1},
    )
    table = _fixed(process, limited)
    router = build_router("nimbus", {"cloud_ttft": CLOUD_TTFT, "routewise": {}})
    router.attach_route_table(table, model_scope={MODEL})
    inner = router.cloud_routewise_router
    pool = next(iter(inner.concurrency_pools.values()))
    assert pool.try_acquire()
    try:
        # Disable and re-enable the route while the in-flight slot is still occupied.
        table.register_route(MODEL, [(process, 1.0), (limited, 0.0)])
        router.refresh_route_table()
        table.register_route(MODEL, [(process, 1.0), (limited, 1.0)])
        router.refresh_route_table()
        restored = next(iter(inner.concurrency_pools.values()))
        assert restored is pool
        assert restored.active == 1
        assert not restored.try_acquire()
    finally:
        pool.release()
    assert restored.active == 0
    assert restored.try_acquire()
    restored.release()


async def test_uncalibrated_quota_only_cloud_pool_does_not_block_local_nimbus_start():
    process = _Process()
    quota_cloud = _Cloud(
        endpoint_id=f"{MODEL}:quota-api",
        provider_type="quota",
        quota={"limit": 100},
        quota_source={"provider": "local", "usage_label": "test-quota", "unit": "requests"},
        route_metadata={"local_quota_fallback": True},
    )
    router = await _nimbus(process, quota_cloud, routewise={})
    try:
        # Uncalibrated quota-only cloud pool is masked -> remote TTFT is inf while local serves.
        resp = await router.chat_completion(MODEL, MESSAGES)
        assert resp["choices"][0]["message"]["content"] == "engine"
        assert math.isinf(process.told[-1].remote_ttft_ms)
    finally:
        await router.stop()


@pytest.mark.parametrize("metadata_only", [False, True])
async def test_fixed_cloud_rejects_resource_routes_and_excludes_them_after_refresh(metadata_only):
    process = _Process(answer_with=_declined())
    resource = _Cloud(endpoint_id="limited", provider_type="concurrency")
    if metadata_only:
        resource.config.provider_type = ""
        resource.config.route_metadata = {"provider_type": "concurrency"}

    with pytest.raises(NimbusRoutingError, match=r"limited.*concurrency.*router_params.routewise"):
        await _nimbus(process, resource)

    cloud = _Cloud()
    table = _fixed(process, cloud)
    router = build_router("nimbus", {"cloud_ttft": CLOUD_TTFT})
    router.attach_route_table(table, model_scope={MODEL})
    table.register_route(MODEL, [(process, 1.0), (resource, 1.0), (cloud, 1.0)])
    router.refresh_route_table()
    assert "router_params.routewise" in router.route_problems()[0]
    assert router.surface_plan(MODEL, 10).cloud == {CLOUD_ID}
    options = RoutingRequestOptions(preferred_endpoint_id="limited")
    reply = await router.chat_completion(MODEL, MESSAGES, routing_options=options)
    assert reply["_routing"]["endpoint_id"] == CLOUD_ID
    assert (process.calls, resource.calls, cloud.calls) == (1, 0, 1)


@pytest.mark.parametrize("metadata_only", [False, True])
@pytest.mark.parametrize("provider_type", ["quota", "concurrency"])
def test_route_problems_rejects_resource_provider_type_on_admission_route(
    provider_type, metadata_only
):
    extra = (
        {"quota": {"limit": 10}, "quota_source": {"provider": "local", "usage_label": "q"}}
        if provider_type == "quota"
        else {"concurrency": {"limit": 2}}
    )
    process = _Process(provider_type=provider_type, **extra)
    if metadata_only:
        process.config.provider_type = ""
        process.config.route_metadata = {"provider_type": provider_type}

    cloud = _Cloud()
    router = build_router("nimbus", {"cloud_ttft": CLOUD_TTFT})
    with pytest.raises(NimbusRoutingError, match="cannot use quota or concurrency"):
        router.attach_route_table(_fixed(process, cloud), model_scope={MODEL})


def test_routing_guide_nimbus_example_has_valid_router_params() -> None:
    guide = Path(__file__).resolve().parents[3] / "docs" / "operator" / "routing.md"
    blocks = re.findall(r"```json\n(.*?)\n```", guide.read_text(), flags=re.DOTALL)
    examples = [json.loads(b) for b in blocks if '"router": "nimbus"' in b]

    assert len(examples) == 1, "the guide should show one router: nimbus example"
    validate_router_config("nimbus", examples[0]["models"][0]["router_params"])
