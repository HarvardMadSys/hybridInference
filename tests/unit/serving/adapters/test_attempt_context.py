"""Unit tests for ``serving.adapters.attempt_context`` and its ``req_ctx`` bridge."""

from __future__ import annotations

import time
from typing import Any

import pytest

from serving.adapters import attempt_context, dispatch_watch, engine_admission, upstream_limiter
from serving.utils import context as req_ctx

pytestmark = pytest.mark.unit


def test_push_attempt_state_inherits_omitted_and_overrides_explicit_none() -> None:
    assert attempt_context.raw_attempt_state() is None
    assert attempt_context.get_attempt_state() == attempt_context.AttemptDispatchState()

    watch = object()
    hold = object()
    with attempt_context.push_attempt_state(
        model="m1",
        provider="p1",
        priority=10,
        queue_deadline=123.0,
        dispatch_watch=watch,
        engine_hold=hold,
    ):
        outer = attempt_context.get_attempt_state()
        assert outer.model == "m1"
        assert outer.provider == "p1"
        assert outer.priority == 10
        assert outer.queue_deadline == 123.0
        assert outer.dispatch_watch is watch
        assert outer.engine_hold is hold
        assert attempt_context.is_attempt_field_set("queue_deadline")
        assert not attempt_context.is_attempt_field_set("admission_terms")

        # Omitted keys inherit; explicit None overrides outer values.
        with attempt_context.push_attempt_state(queue_deadline=None, engine_hold=None):
            inner = attempt_context.get_attempt_state()
            assert inner.model == "m1"
            assert inner.provider == "p1"
            assert inner.priority == 10
            assert inner.dispatch_watch is watch
            assert inner.queue_deadline is None
            assert inner.engine_hold is None
            assert attempt_context.is_attempt_field_set("queue_deadline")
            assert attempt_context.is_attempt_field_set("engine_hold")

        restored = attempt_context.get_attempt_state()
        assert restored == outer

    assert attempt_context.raw_attempt_state() is None
    assert not attempt_context.is_attempt_field_set("model")


def test_push_attempt_state_rejects_unknown_fields() -> None:
    with (
        pytest.raises(TypeError, match="Unknown AttemptDispatchState"),
        attempt_context.push_attempt_state(nonexistent_field=1),
    ):
        pass


def test_explicit_none_in_attempt_state_does_not_leak_outer_req_ctx() -> None:
    limiter = upstream_limiter.UpstreamConcurrencyLimiter(
        initial_limit=1, max_limit=1, acquire_timeout=10.0
    )
    outer_deadline = time.monotonic() + 0.2
    outer_hold = upstream_limiter.EngineHold(1)

    with req_ctx.push(
        **{
            req_ctx.UPSTREAM_QUEUE_DEADLINE: outer_deadline,
            req_ctx.UPSTREAM_ENGINE_HOLD: outer_hold,
        }
    ):
        # Outside any attempt_state push, req_ctx values remain visible.
        _, deadline_bound = limiter._queue_wait()
        assert deadline_bound is True

        # Inside a router push that explicitly clears queue_deadline and engine_hold,
        # outer req_ctx values must not leak through.
        with attempt_context.push_attempt_state(queue_deadline=None, engine_hold=None):
            wait, deadline_bound = limiter._queue_wait()
            assert wait == 10.0
            assert deadline_bound is False
            assert (
                attempt_context.resolve_attempt_field(
                    "engine_hold", lambda: req_ctx.get().get(req_ctx.UPSTREAM_ENGINE_HOLD)
                )
                is None
            )

        # Inside a push that omits queue_deadline (e.g. RouteWise model/provider only),
        # non-router req_ctx values remain readable.
        with attempt_context.push_attempt_state(model="m", provider="p"):
            _, deadline_bound = limiter._queue_wait()
            assert deadline_bound is True


def test_bundle_lease_contextvar_is_shared_between_attempt_context_and_req_ctx() -> None:
    lease = object()
    assert attempt_context.get_bundle_lease() is None
    assert req_ctx.get_bundle_lease() is None

    with req_ctx.push_bundle_lease(lease, bind_task=False):
        assert attempt_context.get_bundle_lease() is lease
        assert req_ctx.get_bundle_lease() is lease

    with attempt_context.push_bundle_lease(lease, bind_task=False):
        assert attempt_context.get_bundle_lease() is lease
        assert req_ctx.get_bundle_lease() is lease

    assert attempt_context.get_bundle_lease() is None
    assert req_ctx.get_bundle_lease() is None


def test_validate_upstream_send_invokes_both_attempt_and_req_ctx_validators() -> None:
    calls: list[tuple[str, Any, str | None]] = []

    def attempt_validator(adapter: Any, key: str | None) -> None:
        calls.append(("attempt", adapter, key))

    def ctx_validator(adapter: Any, key: str | None) -> None:
        calls.append(("ctx", adapter, key))

    adapter = object()
    with (
        req_ctx.push(**{req_ctx.UPSTREAM_SEND_VALIDATOR: ctx_validator}),
        attempt_context.push_attempt_state(send_validator=attempt_validator),
    ):
        req_ctx.validate_upstream_send(adapter, api_key="k1")

    assert calls == [("attempt", adapter, "k1"), ("ctx", adapter, "k1")]

    # Identical validator registered in both is invoked only once.
    calls.clear()
    with (
        req_ctx.push(**{req_ctx.UPSTREAM_SEND_VALIDATOR: attempt_validator}),
        attempt_context.push_attempt_state(send_validator=attempt_validator),
    ):
        req_ctx.validate_upstream_send(adapter, api_key="k2")

    assert calls == [("attempt", adapter, "k2")]


def test_dispatch_guard_is_orthogonal_to_attempt_state_and_send_validator() -> None:
    events: list[tuple[str, Any, str | None]] = []

    def outer_guard() -> None:
        events.append(("outer_guard", None, None))

    def inner_guard() -> None:
        events.append(("inner_guard", None, None))

    def send_validator(adapter: Any, key: str | None) -> None:
        events.append(("send", adapter, key))

    adapter = object()
    assert frozenset(attempt_context.AttemptDispatchState.__slots__) == frozenset(
        {
            "send_validator",
            "priority",
            "queue_deadline",
            "dispatch_watch",
            "engine_hold",
            "admission_terms",
            "model",
            "provider",
        }
    )
    with (
        pytest.raises(TypeError, match="Unknown AttemptDispatchState"),
        attempt_context.push_attempt_state(attempt_validator=lambda _a: None),
    ):
        pass

    # Outside any push both guard and send_validator are no-ops.
    assert attempt_context.get_dispatch_guard() is None
    attempt_context.check_dispatch_guard()
    attempt_context.validate_upstream_send(adapter, api_key="k0")
    assert events == []

    # push_dispatch_guard(None) is a no-op and leaves raw_attempt_state untouched.
    with attempt_context.push_dispatch_guard(None):
        assert attempt_context.get_dispatch_guard() is None
        assert attempt_context.raw_attempt_state() is None

    hold = upstream_limiter.EngineHold(1)
    with attempt_context.push_dispatch_guard(outer_guard):
        assert attempt_context.raw_attempt_state() is None
        assert attempt_context.get_dispatch_guard() is outer_guard

        with attempt_context.push_attempt_state(
            model="m1",
            provider="p1",
            engine_hold=hold,
            send_validator=send_validator,
        ):
            router_state = attempt_context.raw_attempt_state()
            assert router_state is not None

            # Inner guard chains inner then outer without touching router AttemptDispatchState.
            with attempt_context.push_dispatch_guard(inner_guard):
                assert attempt_context.raw_attempt_state() is router_state
                attempt_context.check_dispatch_guard()
                attempt_context.validate_upstream_send(adapter, api_key="k1")

                # Clearing dispatch guard leaves AttemptDispatchState and send_validator intact.
                with attempt_context.clear_dispatch_guard():
                    assert attempt_context.get_dispatch_guard() is None
                    assert attempt_context.raw_attempt_state() is router_state
                    attempt_context.check_dispatch_guard()
                    attempt_context.validate_upstream_send(adapter, api_key="k2")

                assert attempt_context.get_dispatch_guard() is not None
                assert attempt_context.raw_attempt_state() is router_state

            # Exiting inner guard restores outer_guard without touching router_state.
            assert attempt_context.get_dispatch_guard() is outer_guard
            assert attempt_context.raw_attempt_state() is router_state

    assert events == [
        ("inner_guard", None, None),
        ("outer_guard", None, None),
        ("send", adapter, "k1"),
        ("send", adapter, "k2"),
    ]
    assert attempt_context.get_dispatch_guard() is None
    assert attempt_context.raw_attempt_state() is None


def test_dispatch_record_and_engine_admission_read_attempt_context() -> None:
    record = dispatch_watch.DispatchRecord()
    terms = engine_admission.AdmissionTerms(remote_ttft_ms=150.0, session_id="sess-1")

    with (
        req_ctx.push(**{req_ctx.UPSTREAM_DISPATCH_RECORD: record}),
        attempt_context.push_attempt_state(provider="cloud-a", admission_terms=terms),
    ):
        dispatch_watch.report_sent()
        assert record.provider == "cloud-a"
        assert engine_admission.admission_session() == "sess-1"
        fields = engine_admission.admission_lease_fields()
        assert fields["remote_ttft_ms"] == 150.0
        assert fields["session_id"] == "sess-1"


def test_attempt_context_remains_stdlib_only_at_runtime() -> None:
    import subprocess
    import sys
    from pathlib import Path

    module_path = (
        Path(__file__).resolve().parents[4]
        / "apps"
        / "backend"
        / "serving"
        / "adapters"
        / "attempt_context.py"
    )
    code = f"""
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("_isolated_attempt_context", {str(module_path)!r})
assert spec is not None and spec.loader is not None
ac = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ac
spec.loader.exec_module(ac)

loaded_serving = [m for m in sys.modules if m == "serving" or m.startswith("serving.")]
assert not loaded_serving, f"unexpected serving imports: {{loaded_serving}}"
with ac.push_attempt_state(model="m"):
    with ac.push_attempt_state():
        assert ac.get_attempt_state().model == "m"
        assert ac.is_attempt_field_set("model")
        seen = []
        with ac.push_dispatch_guard(lambda: seen.append("g")):
            ac.check_dispatch_guard()
            with ac.clear_dispatch_guard():
                assert ac.get_dispatch_guard() is None
                ac.check_dispatch_guard()
            assert ac.get_attempt_state().model == "m"
        assert seen == ["g"]
        assert ac.get_dispatch_guard() is None
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
