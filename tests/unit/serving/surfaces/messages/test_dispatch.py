"""Unit tests for ``serving.surfaces.messages.dispatch``."""

from __future__ import annotations

import logging
import pathlib
import types
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import pytest

from routing.backends_leaf import LEAF_EXECUTOR_PARAM
from routing.routers import AllCircuitsOpenError, TargetUnavailableError
from serving.adapters.anthropic_translator import (
    ATTEMPT_START_SINK_KEY,
    ROUTING_SINK_KEY,
)
from serving.adapters.upstream_limiter import EngineDeclined
from serving.protocols.reasoning import ReasoningIntent
from serving.surfaces.messages import dispatch as dispatch_mod
from serving.surfaces.messages.dispatch import (
    _MESSAGES_RESPONSE_KEY,
    _MESSAGES_SINK_UPDATE_KEY,
    _MESSAGES_USAGE_SINK_KEY,
    _SPILLED,
    MessagesDispatchBinding,
    _admission_asks,
    _enabled_adapters_for,
    _is_pre_io_reservation_refusal,
    _log_offload,
    _merge_usage_sink,
    _MessagesLeafExecutor,
    _pick_on,
    _RoutedMessagesDispatcher,
    _Spill,
    _SpillCarry,
    _unless_spilled,
    serve_messages_spill_on_cloud,
)
from serving.utils import context as req_ctx


def _iter_code_objects(code: types.CodeType) -> list[types.CodeType]:
    found = [code]
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            found.extend(_iter_code_objects(const))
    return found


def test_dispatch_module_contains_zero_closure_captures() -> None:
    """Every function and method in dispatch.py must be closure-free (co_freevars == ())."""
    assert serve_messages_spill_on_cloud.__code__.co_freevars == ()
    assert dispatch_mod.bind_messages_dispatch.__code__.co_freevars == ()
    assert dispatch_mod.__file__ is not None
    source = pathlib.Path(dispatch_mod.__file__).read_text(encoding="utf-8")
    module_code = compile(source, dispatch_mod.__file__, "exec")
    comprehension_names = {"<genexpr>", "<listcomp>", "<setcomp>", "<dictcomp>"}
    leaking = [
        (c.co_name, c.co_freevars)
        for c in _iter_code_objects(module_code)
        if c.co_freevars and c.co_name not in comprehension_names
    ]
    assert leaking == []


def test_admission_asks_translates_tool_choice_variants() -> None:
    """_admission_asks maps Anthropic tool_choice variants to chat admission asks."""
    assert _admission_asks({}) == {}
    tools = [{"name": "bash", "input_schema": {"type": "object"}}]
    assert _admission_asks(
        {
            "tools": tools,
            "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
        }
    ) == {
        "tools": tools,
        "tool_choice": "required",
        "parallel_tool_calls": False,
    }
    assert _admission_asks({"tool_choice": {"type": "auto"}}) == {"tool_choice": "auto"}
    assert _admission_asks({"tool_choice": {"type": "none"}}) == {"tool_choice": "none"}


@pytest.mark.asyncio
async def test_unless_spilled_captures_engine_declined_decision() -> None:
    """_unless_spilled intercepts EngineDeclined when a _Spill is active and re-raises otherwise."""

    async def _decline() -> str:
        raise EngineDeclined("kv_cache_high")

    spill = _Spill(offload="last_resort")
    result = await _unless_spilled(_decline(), spill)
    assert result is _SPILLED
    assert spill.offload == "kv_cache_high"

    with pytest.raises(EngineDeclined):
        await _unless_spilled(_decline(), None)


def test_is_pre_io_reservation_refusal_excludes_post_upstream_errors() -> None:
    """Only pre-I/O TargetUnavailableError / AllCircuitsOpenError advance ordered scopes."""
    clean_unavail = TargetUnavailableError("quota exhausted")
    assert _is_pre_io_reservation_refusal(clean_unavail) is True

    post_io = AllCircuitsOpenError("all open")
    post_io.prior_upstream_error = RuntimeError("502 after send")  # type: ignore[attr-defined]
    assert _is_pre_io_reservation_refusal(post_io) is False
    assert _is_pre_io_reservation_refusal(RuntimeError("boom")) is False


def test_merge_usage_sink_merges_routing_and_preserves_scalar_keys() -> None:
    """_merge_usage_sink merges _routing dicts incrementally and copies other sink keys."""
    sink: dict[str, Any] = {}
    merged = _merge_usage_sink(
        sink,
        {
            ROUTING_SINK_KEY: {"endpoint_id": "m:ep1", "provider": "anthropic"},
            ATTEMPT_START_SINK_KEY: 100.5,
        },
        None,
    )
    assert merged is not None
    assert sink[ATTEMPT_START_SINK_KEY] == 100.5
    assert sink[ROUTING_SINK_KEY]["endpoint_id"] == "m:ep1"


@dataclass
class _StubConfig:
    id: str = "claude-sonnet-4-6"
    endpoint_id: str = "claude-sonnet-4-6:ep1"
    provider: str = "openai"
    pricing: dict[str, float] = field(default_factory=lambda: {"prompt": 1.0, "completion": 2.0})
    priority_scheduling: bool = True
    supports_reasoning: bool = False
    reasoning_effort_levels: tuple[str, ...] | None = None
    reasoning_effort_map: dict[str, Any] | None = None
    supports_structured_output: bool = False


class _StubAdapter:
    def __init__(
        self,
        endpoint_id: str,
        *,
        native_format: str = "openai",
        has_capacity: bool = True,
        modalities: frozenset[str] = frozenset({"text"}),
    ) -> None:
        self.endpoint_id = endpoint_id
        self.native_format = native_format
        self._has_capacity = has_capacity
        self._modalities = modalities
        self.config = _StubConfig(endpoint_id=endpoint_id)

    def has_capacity_for_role(self, _role: str) -> bool:
        return self._has_capacity

    def supports_input_modalities(self, required: frozenset[str]) -> bool:
        return required.issubset(self._modalities)

    def _anthropic_to_openai(
        self, body: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return list(body.get("messages") or []), {"max_tokens": body.get("max_tokens", 16)}


def test_enabled_adapters_and_pick_on_respect_weights_modalities_and_key_tier() -> None:
    """_enabled_adapters_for filters zero-weight routes; _pick_on prefers role capacity."""
    deferred = _StubAdapter("m:ep-deferred", has_capacity=False)
    ready = _StubAdapter("m:ep-ready", has_capacity=True)
    disabled = _StubAdapter("m:ep-off", has_capacity=True)

    @dataclass
    class _Route:
        adapters: list[tuple[Any, float]]

    class _RouterExec:
        def eligible_adapters(
            self, _canonical: str, *, endpoint_scope: frozenset[str] | None = None
        ) -> list[tuple[Any, float]]:
            entries = [(deferred, 1.0), (ready, 1.0)]
            if endpoint_scope is None:
                return entries
            return [e for e in entries if e[0].endpoint_id in endpoint_scope]

    route = _Route(adapters=[(deferred, 1.0), (ready, 1.0), (disabled, 0.0)])
    assert _enabled_adapters_for(object(), "m", route) == [deferred, ready]

    exec_stub = _RouterExec()
    chosen = _pick_on(
        exec_stub,
        "m",
        "free",
        frozenset({"m:ep-deferred", "m:ep-ready"}),
        modalities=frozenset({"text"}),
    )
    assert chosen is ready
    assert _pick_on(exec_stub, "m", "free", frozenset()) is None


def test_dispatch_binding_prefill_health_and_security_gate_methods() -> None:
    """MessagesDispatchBinding replaces handler closures for prefill, failure, and gate hooks."""
    forgotten: list[str] = []
    acquired: list[tuple[Any, ...]] = []
    failures: list[tuple[str, dict[str, Any]]] = []
    ended: list[Any] = []
    gate_calls: list[dict[str, Any]] = []

    class _PrefillLoad:
        def forget_endpoint(self, ep_id: str) -> None:
            forgotten.append(ep_id)

        def uncached_estimate(self, ep_id: str, tokens: int, affinity: str, **kw: Any) -> int:
            del ep_id, affinity, kw
            return tokens

        def acquire(self, ep_id: str, tokens: int, **kw: Any) -> str:
            acquired.append((ep_id, tokens, kw))
            return "prefill-lease-1"

    class _HealthRegistry:
        def record_failure(self, ep_id: str, **kw: Any) -> None:
            failures.append((ep_id, kw))

        def end_dispatch(self, claim: Any) -> None:
            ended.append(claim)

    class _SecurityGate:
        def check_attempt(self, **kw: Any) -> None:
            gate_calls.append(kw)

    adapter = _StubAdapter("m:local-1")
    binding = MessagesDispatchBinding(
        execution=object(),  # type: ignore[arg-type]
        adapter=adapter,
        dispatcher=None,
        dispatch_body={"model": "m", "messages": []},
        dispatch_endpoint_id="m:local-1",
        dispatch_target=adapter,
        dispatch_claim="claim-1",
        owns_endpoint_lifecycle=True,
        observation_router=None,
        health_registry=_HealthRegistry(),
        prefill_load=_PrefillLoad(),
        prefill_tokens=120,
        prefill_messages=[{"role": "user", "content": "hi"}],
        prefill_tools=None,
        prefill_affinity="aff-1",
        prefill_fingerprint="fp-1",
        prefill_anchor="anc-1",
        schedules_by_priority=True,
        admission_spill=None,
        admission_terms={},
        security_gate=_SecurityGate(),
        caller_role_for_gate="free",
        model_role_exempt=False,
        gate_model_id="m",
    )

    with req_ctx.push(user_id="u-1", user_name="alice"):
        lease = binding.begin_prefill()
        assert lease == "prefill-lease-1"
        assert req_ctx.get().get(req_ctx.UPSTREAM_PRIORITY) is not None

        conn_err = aiohttp.ClientConnectionError("reset")
        binding.record_dispatch_failure(reason="messages_exception", detail="boom", exc=conn_err)

    assert forgotten == ["m:local-1"]
    assert len(failures) == 1
    assert failures[0][0] == "m:local-1"
    assert failures[0][1]["caller_id"] == "account:u-1"

    binding.check_initial_security_gate()
    prompt_free_validator = binding.make_upstream_send_validator()
    prompt_free_validator(adapter, "sk-1")
    binding.validate_upstream_send(adapter, "sk-2")
    assert len(gate_calls) == 3
    assert gate_calls[1]["selected_api_key"] == "sk-1"
    assert "messages" not in gate_calls[1]
    assert gate_calls[2]["selected_api_key"] == "sk-2"

    binding.release_unstarted_stream()
    assert ended == ["claim-1"]


@pytest.mark.asyncio
async def test_leaf_executor_and_routed_dispatcher_ordered_scope_fallback() -> None:
    """_RoutedMessagesDispatcher advances across pre-I/O refusals and unwraps leaf envelopes."""
    native = _StubAdapter("m:native-1", native_format="anthropic")
    oai = _StubAdapter("m:oai-1", native_format="openai")

    async def _oai_chat(messages: list[dict[str, Any]], **params: Any) -> dict[str, Any]:
        del messages, params
        return {
            "id": "chatcmpl-1",
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "from-oai"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            "_routing": {"endpoint_id": "m:oai-1", "provider": "openai"},
        }

    oai.chat_completion = _oai_chat  # type: ignore[attr-defined]

    seen_scopes: list[frozenset[str] | None] = []

    class _FakeRouteWise:
        async def chat_completion(
            self, _model: str, messages: list[dict[str, Any]], **params: Any
        ) -> dict[str, Any]:
            opts = params["routing_options"]
            seen_scopes.append(opts.endpoint_scope)
            if opts.endpoint_scope == frozenset({"m:native-1"}):
                raise TargetUnavailableError("native quota full")
            leaf: _MessagesLeafExecutor = params[LEAF_EXECUTOR_PARAM]
            envelope = await leaf.execute_unary(oai, messages, params)
            assert _MESSAGES_RESPONSE_KEY in envelope
            assert _MESSAGES_USAGE_SINK_KEY in envelope
            return envelope

    dispatcher = _RoutedMessagesDispatcher(
        router=_FakeRouteWise(),  # type: ignore[arg-type]
        canonical="m",
        representative_adapter=oai,
        modalities=frozenset({"text"}),
        ordered_endpoint_ids=("m:native-1", "m:oai-1"),
        openai_routes=[oai],
    )
    sink: dict[str, Any] = {}
    resp = await dispatcher.messages(
        {"model": "m", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]},
        request_id="req-ordered-1",
        usage_sink=sink,
    )
    assert seen_scopes == [frozenset({"m:native-1"}), frozenset({"m:oai-1"})]
    assert resp["content"][0]["text"] == "from-oai"
    assert sink[ROUTING_SINK_KEY]["endpoint_id"] == "m:oai-1"
    assert native.endpoint_id == "m:native-1"


@pytest.mark.asyncio
async def test_leaf_executor_native_stream_emits_blocks_and_sink_update() -> None:
    """_MessagesLeafExecutor.execute_stream frames complete native SSE blocks and trailing sink."""
    native = _StubAdapter("m:native-stream", native_format="anthropic")

    async def _stream_messages(
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any],
        extra_headers: dict[str, str] | None,
    ):
        del body, request_id, extra_headers
        usage_sink["input_tokens"] = 4
        usage_sink["output_tokens"] = 2
        yield b'event: message_start\ndata: {"type":"message_start","message":{"id":"m1"}}\n\n'
        yield b'event: message_stop\ndata: {"type":"message_stop"}'

    native.stream_messages = _stream_messages  # type: ignore[attr-defined]
    leaf = _MessagesLeafExecutor(
        raw_body={"model": "m", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
        request_id="req-leaf-stream",
        extra_headers=None,
        auto_selection=None,
        resolved=None,
        intent=ReasoningIntent(),
        openai_routes=[],
        session_id=None,
    )
    items = [item async for item in leaf.execute_stream(native, [], {})]
    byte_frames = [x for x in items if isinstance(x, bytes)]
    sink_updates = [x for x in items if isinstance(x, dict) and _MESSAGES_SINK_UPDATE_KEY in x]
    assert b"message_stop" in b"".join(byte_frames)
    assert len(sink_updates) == 1
    assert sink_updates[0][_MESSAGES_SINK_UPDATE_KEY]["output_tokens"] == 2


@pytest.mark.asyncio
async def test_serve_messages_spill_on_cloud_logs_undispatched_error_and_releases_on_raise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """serve_messages_spill_on_cloud logs pre-claim cloud errors and releases child execution on raise."""
    released: list[bool] = []

    class _ChildExec:
        handed_off = False

        def release(self) -> None:
            released.append(True)

    class _ForkSource:
        def fork_child_execution(self) -> _ChildExec:
            return _ChildExec()

    @dataclass(frozen=True)
    class _Constraints:
        pin_model: bool = False
        reasoning_intent: ReasoningIntent | None = None

    @dataclass(frozen=True)
    class _ErrOutcome:
        status: int = 503
        message: str = "No provider is currently available"
        error_type: str = "overloaded_error"

    @dataclass
    class _Services:
        log_store: Any = field(default_factory=object)
        op_store: Any = "op-store"
        completions_logger: Any = "comp-logger"

    @dataclass
    class _Ctx:
        user_ctx: dict[str, Any] = field(default_factory=lambda: {"user_id": "u-42"})

    logged_rows: list[dict[str, Any]] = []
    seen_carries: list[_SpillCarry] = []

    async def _fake_execute(
        body: Any,
        ctx: Any,
        services: Any,
        constraints: _Constraints,
        *,
        carry: _SpillCarry,
    ) -> Any:
        del body, ctx, services
        assert constraints.pin_model is True
        seen_carries.append(carry)
        return _ErrOutcome()

    logger_name = "serving.servers.routers.anthropic_messages"
    with caplog.at_level(logging.INFO, logger=logger_name):
        outcome = await serve_messages_spill_on_cloud(
            _Spill(offload="kv_cache_high"),
            fork_source=_ForkSource(),
            canonical="glm-5",
            model_id="glm-5-alias",
            served_model_id="glm-5",
            request_id="req-spill-1",
            start=100.0,
            nimbus=None,
            locked_body={"model": "glm-5", "max_tokens": 16, "messages": []},
            request_payload_for_log={"model": "glm-5-alias", "max_tokens": 16, "messages": []},
            messages_for_log=[],
            params_for_log={"surface": "anthropic_messages"},
            metadata={
                "surface": "anthropic_messages",
                "endpoint_id": "glm-5:local-1",
                "nimbus": {"pool": "local"},
                "reasoning_effort": {"requested": "xhigh", "sent": "high"},
                "session_id": "sess-1",
            },
            auto_selection=None,
            reroute_info=None,
            carry=None,
            ctx=_Ctx(),  # type: ignore[arg-type]
            services=_Services(),
            constraints=_Constraints(),
            intent=ReasoningIntent(),
            execute_fn=_fake_execute,
            schedule_log_fn=lambda **kw: logged_rows.append(kw),
        )

    assert outcome.status == 503
    assert len(seen_carries) == 1
    assert seen_carries[0].alias_input == "glm-5-alias"
    assert len(logged_rows) == 1
    row = logged_rows[0]
    assert row["provider"] == "router"
    assert row["charge"] is False
    assert row["metadata"]["offload"] == "kv_cache_high"
    assert "endpoint_id" not in row["metadata"]
    assert "nimbus" not in row["metadata"]
    assert "reasoning_effort" not in row["metadata"]
    assert any(r.msg == "route_offload" for r in caplog.records)

    async def _raising_execute(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("unexpected crash")

    with pytest.raises(RuntimeError, match="unexpected crash"):
        await serve_messages_spill_on_cloud(
            _Spill(offload="kv_cache_high"),
            fork_source=_ForkSource(),
            canonical="glm-5",
            model_id="glm-5",
            served_model_id="glm-5",
            request_id="req-spill-2",
            start=100.0,
            nimbus=None,
            locked_body={"model": "glm-5", "max_tokens": 16, "messages": []},
            request_payload_for_log={"model": "glm-5", "max_tokens": 16, "messages": []},
            messages_for_log=[],
            params_for_log={},
            metadata={},
            auto_selection=None,
            reroute_info=None,
            carry=None,
            ctx=_Ctx(),  # type: ignore[arg-type]
            services=_Services(),
            constraints=_Constraints(),
            intent=ReasoningIntent(),
            execute_fn=_raising_execute,
            schedule_log_fn=lambda **kw: logged_rows.append(kw),
        )
    assert released == [True]
    _log_offload("glm-5", "manual", "req-offload")


def test_bind_messages_dispatch_claims_direct_endpoint_and_sanitizes_openai_body() -> None:
    """bind_messages_dispatch claims endpoint health, strips cache_control, and sizes prefill."""
    adapter = _StubAdapter("glm-5:oai-1", native_format="openai")
    ensured: list[str] = []
    claimed: list[str] = []

    class _Health:
        def ensure(self, ep_id: str) -> None:
            ensured.append(ep_id)

        def begin_dispatch(self, ep_id: str) -> str:
            claimed.append(ep_id)
            return f"claim:{ep_id}"

    class _RouterExec:
        endpoint_health_registry = _Health()
        prefill_load = object()

    @dataclass
    class _Bundle:
        model_id: str = "glm-5"
        router: Any = None

    class _Exec:
        bundle = _Bundle()
        effective_router_exec = _RouterExec()
        security_gate = None

        def lease_scope(self) -> None:
            return None

    @dataclass
    class _Route:
        adapters: list[tuple[Any, float]]

    @dataclass
    class _Services:
        dispatch: Any = None
        app_services: Any = None
        router: Any = None

    @dataclass
    class _Constraints:
        adapter_requirement: Any = None
        batch_routes_only: bool = False

    from serving.surfaces.messages.models import PreparedMessagesRequest

    body: dict[str, Any] = {
        "model": "glm-5",
        "max_tokens": 32,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hello", "cache_control": {"type": "ephemeral"}}
                ],
            }
        ],
    }
    prepared = PreparedMessagesRequest(
        request_id="req-bind-1",
        start=1.0,
        asked_model="glm-5",
        asked_model_for_gate="glm-5",
        canonical="glm-5",
        route_model="glm-5",
        served_model_id="glm-5",
        all_served_names=frozenset(),
        request_payload_for_log=dict(body),
        messages_for_log=body["messages"],
        params_for_log={},
        declared_session=None,
        forwarded_headers={},
        intent=ReasoningIntent(),
        resolved_reasoning=None,
        reasoning_scope=None,
        foreign_thinking_stripped=False,
        is_synthetic_probe=False,
        caller_role_for_gate="free",
        model_role_exempt=False,
        reroute_info=None,
        orig_reasoning_effort=None,
        had_reasoning_effort=False,
    )
    carry = _SpillCarry(request_id="req-bind-1", start=1.0, offload="kv_cache_high")
    result = dispatch_mod.bind_messages_dispatch(
        _Exec(),  # type: ignore[arg-type]
        prepared=prepared,
        body=body,
        route=_Route(adapters=[(adapter, 1.0)]),
        adapter=adapter,
        model_id="glm-5",
        user_ctx={"role": "free"},
        services=_Services(),
        constraints=_Constraints(),
        carry=carry,
        auto_selection=None,
        affinity_key="aff-1",
    )
    assert isinstance(result, MessagesDispatchBinding)
    assert carry.dispatched is True
    assert ensured == ["glm-5:oai-1"]
    assert claimed == ["glm-5:oai-1"]
    assert result.dispatch_claim == "claim:glm-5:oai-1"
    assert "cache_control" not in body["messages"][0]["content"][0]
    assert result.prefill_tokens > 0
