"""Unit tests for closure-free Messages post-dispatch settlement and logging."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from serving.adapters.anthropic_translator import OPENAI_USAGE_SINK_KEY, ROUTING_SINK_KEY
from serving.protocols.reasoning import ReasoningIntent
from serving.surfaces.messages import settlement
from serving.surfaces.messages.dispatch import MessagesDispatchBinding
from serving.surfaces.messages.models import PreparedMessagesRequest
from serving.surfaces.messages.settlement import (
    MessagesSettlementContext,
    _error_frame,
    _finalize_cancelled_message,
    _map_upstream_status,
    _record_messages_routewise_observation,
    _resolve_messages_log_routing,
    _schedule_log_store_task,
    log_and_observe_unary_failure,
)


def _collect_freevars(source_path: Path) -> dict[str, tuple[str, ...]]:
    code = compile(source_path.read_text(encoding="utf-8"), str(source_path), "exec")
    found: dict[str, tuple[str, ...]] = {}

    def walk(c: Any, prefix: str = "") -> None:
        name = f"{prefix}.{c.co_name}" if prefix else c.co_name
        if c.co_freevars:
            found[name] = c.co_freevars
        for const in c.co_consts:
            if hasattr(const, "co_code"):
                walk(const, name)

    walk(code)
    return found


def test_settlement_module_is_closure_free_and_has_no_reverse_host_callbacks() -> None:
    source_path = Path(settlement.__file__)
    text = source_path.read_text(encoding="utf-8")
    assert "host_module" not in text
    assert "sys.modules" not in text

    freevars = _collect_freevars(source_path)
    offenders = {k: v for k, v in freevars.items() if not k.endswith(".<dictcomp>")}
    assert offenders == {}


@pytest.mark.parametrize(
    ("upstream_status", "expected_status", "expected_type"),
    [
        (401, 502, "api_error"),
        (402, 502, "api_error"),
        (403, 502, "api_error"),
        (400, 400, "invalid_request_error"),
        (429, 429, "rate_limit_error"),
        (503, 503, "overloaded_error"),
        (529, 529, "overloaded_error"),
    ],
)
def test_map_upstream_status_and_error_frame(
    upstream_status: int, expected_status: int, expected_type: str
) -> None:
    assert _map_upstream_status(upstream_status) == (expected_status, expected_type)
    frame = _error_frame(expected_type, "scrubbed")
    assert frame.startswith(b"event: error\ndata: ")
    assert frame.endswith(b"\n\n")


def test_schedule_log_store_task_preserves_three_state_cache_and_charges(monkeypatch) -> None:
    logged: list[tuple[str, dict[str, Any]]] = []
    charges: list[dict[str, Any]] = []
    monkeypatch.setattr(
        settlement.spend_ledger,
        "charge",
        lambda op_store, user_id, usage, pricing, **kw: charges.append(usage),
    )

    cl = SimpleNamespace(schedule_log=lambda req_id, payload: logged.append((req_id, payload)))
    _schedule_log_store_task(
        request_id="req-1",
        model_id="claude-sonnet-4-6",
        served_model_id="claude-sonnet-4-6",
        provider="anthropic",
        usage={"input_tokens": 10, "output_tokens": 5},
        latency_ms=42,
        status_code=499,
        pricing={"prompt": "3", "completion": "15"},
        metadata={"api_key_id": 9},
        params={"stream": True},
        operator_error="upstream detail",
        op_store=object(),
        user_id="u-1",
        completions_logger=cl,
        charge=True,
    )

    assert len(logged) == 1
    req_id, payload = logged[0]
    assert req_id == "req-1"
    assert "cache_read_tokens" not in payload["usage"]
    assert "cache_write_tokens" not in payload["usage"]
    assert payload["usage"] == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    assert payload["metadata"]["operator_error"] == "upstream detail"
    assert len(charges) == 1


def test_resolve_routing_and_unary_failure_compose_prepared_and_binding(monkeypatch) -> None:
    adapter = SimpleNamespace(
        config=SimpleNamespace(
            id="m1",
            provider="openrouter",
            base_url="https://openrouter.ai/api/v1",
            pricing={"prompt": "1", "completion": "2"},
        )
    )
    router_exec = SimpleNamespace(routes={})
    prov, pricing, meta, cost, rinfo = _resolve_messages_log_routing(
        base_metadata={"surface": "anthropic_messages", "endpoint_id": "m1:local"},
        raw_routing={
            "provider": "zai",
            "endpoint_id": "m1:zai-api",
            "pricing": {"prompt": "2", "completion": "4"},
            "upstream_cost_usd": 0.0125,
        },
        fallback_adapter=adapter,
        router_exec=router_exec,
        canonical="m1",
        request_id="req-2",
        router_dispatched=True,
    )
    assert prov == "zai"
    assert pricing == {"prompt": "2", "completion": "4"}
    assert meta["endpoint_id"] == "m1:zai-api"
    assert cost == pytest.approx(0.0125)
    assert rinfo is not None

    captured_rows: list[dict[str, Any]] = []
    observations: list[dict[str, Any]] = []
    monkeypatch.setattr(
        settlement,
        "_schedule_log_store_task",
        lambda **kw: captured_rows.append(kw),
    )
    comp_logger = SimpleNamespace(
        record_routing_observation=lambda rw, canon, routing, **kw: observations.append(kw)
    )
    rw_router = MagicMock()

    prepared = PreparedMessagesRequest(
        request_id="req-err",
        start=time.time() - 0.05,
        asked_model="m1",
        asked_model_for_gate="m1",
        canonical="m1",
        route_model="m1",
        served_model_id="m1",
        intent=ReasoningIntent(),
        resolved_reasoning=None,
        reasoning_scope=None,
        declared_session=None,
        forwarded_headers={},
        request_payload_for_log={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
        messages_for_log=[{"role": "user", "content": "hi"}],
        params_for_log={"surface": "anthropic_messages"},
        foreign_thinking_stripped=False,
        is_synthetic_probe=False,
        caller_role_for_gate="free",
        model_role_exempt=False,
        reroute_info=None,
        all_served_names=frozenset(),
        orig_reasoning_effort=None,
        had_reasoning_effort=False,
    )
    binding = MessagesDispatchBinding(
        execution=SimpleNamespace(effective_router_exec=router_exec),  # type: ignore[arg-type]
        adapter=adapter,
        dispatcher=object(),  # type: ignore[arg-type]
        dispatch_body={"model": "m1"},
        dispatch_endpoint_id="m1:local",
        dispatch_target=adapter,
        dispatch_claim=None,
        owns_endpoint_lifecycle=False,
        observation_router=rw_router,
        health_registry=MagicMock(),
        prefill_load=MagicMock(),
        prefill_tokens=8,
        prefill_messages=[{"role": "user", "content": "hi"}],
        prefill_tools=None,
        prefill_affinity="_anon",
        prefill_fingerprint="fp-1",
        prefill_anchor=None,
        schedules_by_priority=False,
        admission_spill=None,
        admission_terms={},
        security_gate=None,
        caller_role_for_gate="free",
        model_role_exempt=False,
        gate_model_id="m1",
        is_shadow_dispatch=False,
        nimbus=None,
        offload_reason=None,
        locked_body=None,
        lowered_effort=None,
    )
    ctx = MessagesSettlementContext(
        prepared=prepared,
        binding=binding,
        metadata={"surface": "anthropic_messages"},
        is_shadow=False,
        log_store=object(),
        op_store=object(),
        user_id="u-1",
        completions_logger=comp_logger,
    )

    err = RuntimeError("boom")
    ctx.log_unary_failure(
        err,
        request_usage={ROUTING_SINK_KEY: {"provider": "zai", "endpoint_id": "m1:zai-api"}},
        status_code=502,
        error_message="Bad gateway",
        operator_error="boom",
    )

    assert len(captured_rows) == 1
    assert captured_rows[0]["status_code"] == 502
    assert captured_rows[0]["provider"] == "zai"
    assert len(observations) == 1
    assert observations[0]["success"] is False

    captured_rows.clear()
    log_and_observe_unary_failure(
        err,
        status_code=503,
        error_message="Unavailable",
        operator_error="circuit open",
        request_usage={},
        metadata={"endpoint_id": "m1:local"},
        adapter=adapter,
        effective_router_exec=router_exec,
        canonical="m1",
        request_id="req-3",
        router_dispatched=True,
        observation_router=rw_router,
        is_synthetic_probe=False,
        is_shadow=False,
        completions_logger=comp_logger,
        start=time.time(),
        log_store=object(),
        params_for_log={},
        messages_for_log=[],
        request_payload_for_log=None,
        served_model_id="m1",
        observe=False,
    )
    assert len(captured_rows) == 1
    assert captured_rows[0]["provider"] == "router"
    assert "endpoint_id" not in captured_rows[0]["metadata"]


def test_finalize_cancelled_message_and_routewise_observation(monkeypatch) -> None:
    charged: list[dict[str, Any]] = []
    logged: list[dict[str, Any]] = []
    monkeypatch.setattr(
        settlement.spend_ledger,
        "charge",
        lambda op_store, user_id, usage, pricing, **kw: charged.append(usage),
    )
    monkeypatch.setattr(
        settlement,
        "_schedule_log_store_task",
        lambda **kw: logged.append(kw),
    )
    adapter = SimpleNamespace(
        config=SimpleNamespace(provider="anthropic", pricing={"prompt": "3", "completion": "15"})
    )
    _finalize_cancelled_message(
        sent=True,
        timed_out=True,
        adapter=adapter,
        canonical="claude",
        request_id="req-cancel",
        request_payload={"messages": [{"role": "user", "content": "hello world"}]},
        messages_for_log=[{"role": "user", "content": "hello world"}],
        metadata={"api_key_id": 3},
        params_for_log={},
        start=time.time(),
        log_store=object(),
        op_store=object(),
        user_id="u-2",
        completions_logger=SimpleNamespace(schedule_log=lambda *_: None),
    )
    assert len(charged) == 1
    assert charged[0]["prompt_tokens"] > 0
    assert logged[0]["status_code"] == 504
    assert logged[0]["metadata"]["terminal_state"] == "request_timeout"
    assert logged[0]["metadata"]["usage_estimated"] is True

    obs: list[dict[str, Any]] = []
    comp_logger = SimpleNamespace(
        record_routing_observation=lambda rw, canon, routing, **kw: obs.append(kw)
    )
    _record_messages_routewise_observation(
        completions_logger=comp_logger,
        routewise_router=MagicMock(),
        canonical="claude",
        routing={"endpoint_id": "claude:ant"},
        request_id="req-obs",
        ttft_ms=120,
        total_latency_ms=450.0,
        usage_source={
            OPENAI_USAGE_SINK_KEY: {
                "prompt_tokens": 50,
                "completion_tokens": 20,
                "cache_read_tokens": 30,
            }
        },
        success=True,
    )
    assert obs[0]["prompt_tokens"] == 50
    assert obs[0]["completion_tokens"] == 20
    assert obs[0]["cached_tokens"] == 30
    assert obs[0]["ttft_ms"] == 120.0
