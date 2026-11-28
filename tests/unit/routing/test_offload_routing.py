"""Queue-wait offload in FixedRouter (``routing.offload``).

The adapters here take a real outbound slot from the process-wide
``UpstreamConcurrencyLimiter`` before answering, so the tests exercise the whole
chain an offload depends on: the router arms a queue deadline around an attempt,
the limiter ends that attempt's wait, and the router sends the request on to the
offload route.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import pytest

from routing import offload
from routing.endpoint_health import _CircuitState
from routing.engine_wait import EngineWaitExpired
from routing.offload import (
    OFFLOAD_ENGINE_WAIT,
    OFFLOAD_LAST_RESORT,
    OFFLOAD_MAX_WAIT_SECONDS,
    OFFLOAD_QUEUE_WAIT,
    FallbackOrder,
    OffloadPolicy,
    abandoned_for_offload,
    ended_in_gateway_queue,
)
from routing.protocols import RoutingRequestOptions
from routing.routers import AllCircuitsOpenError, FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import (
    UpstreamConcurrencyLimiter,
    UpstreamQueueWaitExpired,
    UpstreamSaturated,
    reset_upstream_limiter,
    upstream_slot,
)
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

MODEL = "m"
MESSAGES = [{"role": "user", "content": "hi"}]
KEY = "shared-key"
UNSET = object()


class _SlotAdapter(BaseAdapter):
    """Answer with the provider label after holding an outbound slot.

    Records the queue deadline each call ran under, so a test can tell which
    attempts the router armed.
    """

    def __init__(
        self,
        provider: str,
        *,
        route_id: str | None = None,
        fail_with: BaseException | None = None,
        local: bool = False,
        context_length: int = 8192,
    ) -> None:
        base_url = "http://localhost:8000/v1" if local else f"https://{provider}.example/v1"
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider=provider,
                base_url=base_url,
                endpoint_id=f"{MODEL}:{provider}-api",
                route_metadata={"route_id": route_id} if route_id else {},
                context_length=context_length,
            )
        )
        self.fail_with = fail_with
        self.calls = 0
        self.deadlines: list[Any] = []

    def _record(self) -> None:
        self.calls += 1
        self.deadlines.append(req_ctx.get().get(req_ctx.UPSTREAM_QUEUE_DEADLINE, UNSET))

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        self._record()
        async with upstream_slot(self.config.provider, KEY, base_url=self.config.base_url):
            if self.fail_with is not None:
                raise self.fail_with
            return self.format_response(content=self.config.provider, model=MODEL)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[str, None]:
        self._record()
        async with upstream_slot(self.config.provider, KEY, base_url=self.config.base_url):
            if self.fail_with is not None:
                raise self.fail_with
            yield self.format_stream_chunk(content=self.config.provider, model=MODEL)


class _Policies:
    """Minimal offload policy source: ``get_offload_policy`` from a dict."""

    def __init__(self, policies: dict[str, OffloadPolicy] | None = None) -> None:
        self.policies = dict(policies or {})

    def get_offload_policy(self, model_id: str) -> OffloadPolicy | None:
        return self.policies.get(model_id)


class _BrokenPolicies:
    def get_offload_policy(self, model_id: str) -> OffloadPolicy | None:
        raise RuntimeError("policy store unavailable")


@pytest.fixture
def limiter():
    """One slot per provider key and a long acquire timeout.

    The timeout is far longer than any offload wait below, so a test that
    finishes quickly proves the offload deadline -- not the limiter's own
    timeout -- ended the wait.
    """
    installed = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=10.0)
    reset_upstream_limiter(installed)
    yield installed
    reset_upstream_limiter()


@pytest.fixture(autouse=True)
def _first_draw_wins(monkeypatch):
    """Make the weighted draw pick the first candidate, so the primary is known."""
    monkeypatch.setattr("random.random", lambda: 0.0)


async def _saturate(limiter: UpstreamConcurrencyLimiter, adapter: BaseAdapter):
    """Hold the adapter's only outbound slot, so its next request must queue."""
    return await limiter.acquire(adapter.config.provider, KEY, base_url=adapter.config.base_url)


def _router(
    routes: list[tuple[BaseAdapter, float]],
    policy: OffloadPolicy | None = None,
    *,
    source: Any = None,
) -> FixedRouter:
    if source is None:
        source = _Policies({MODEL: policy} if policy is not None else {})
    router = FixedRouter(offload_policy_resolver=source)
    router.register_route(MODEL, routes)
    return router


def _policy(route_id: str = "offload", wait_seconds: float = 0.05) -> OffloadPolicy:
    return OffloadPolicy(route_id=route_id, wait_seconds=wait_seconds)


# --------------------------------------------------------------- the values


@pytest.mark.parametrize(
    ("route_id", "wait_seconds"),
    [
        ("", 1.0),
        ("   ", 1.0),
        (None, 1.0),
        ("r", 0),
        ("r", -1.0),
        ("r", float("nan")),
        ("r", float("inf")),
        ("r", True),
        ("r", "5"),
    ],
)
def test_policy_rejects_values_routing_could_not_honor(route_id, wait_seconds):
    with pytest.raises(ValueError):
        OffloadPolicy(route_id=route_id, wait_seconds=wait_seconds)


def test_policy_normalizes_an_integer_wait_to_float():
    policy = OffloadPolicy(route_id="r", wait_seconds=3)
    assert policy.wait_seconds == 3.0
    assert isinstance(policy.wait_seconds, float)


def test_engine_wait_keeps_the_base_for_a_warm_prompt():
    """A prefix already resident prefills ~nothing and waits the base, unchanged."""
    policy = _policy(wait_seconds=0.05)
    assert policy.engine_wait_seconds(0) == 0.05
    assert policy.engine_wait_seconds(-1) == 0.05


def test_engine_wait_adds_a_prefill_allowance_to_the_base(monkeypatch):
    """The allowance is calibrated in tokens/second, independent of the base.

    The old proportional form made a low base cancel the same measured prefills
    it was meant to protect. With an additive rate, 0.3 s still covers the
    measured 18.3k case, while a 2 s base receives the same 3.58 s prefill
    allowance rather than reaching the cap at ~12k tokens.
    """
    monkeypatch.setattr(offload, "OFFLOAD_ENGINE_WAIT_EXTENSION", True)
    measured_tail = [
        (1_819, 0.56),
        (2_659, 0.97),
        (4_519, 0.86),
        (9_119, 1.79),
        (18_319, 1.79),
    ]
    for base in (0.3, 0.8, 2.0):
        policy = _policy(wait_seconds=base)
        for tokens, measured in measured_tail:
            assert measured < policy.engine_wait_seconds(tokens)

    policy = _policy(wait_seconds=0.8)
    assert policy.engine_wait_seconds(4_096) == pytest.approx(2.4)
    assert policy.engine_wait_seconds(2_659) == pytest.approx(1.84, abs=0.01)
    assert policy.engine_wait_seconds(4_519) == pytest.approx(2.57, abs=0.01)
    assert policy.engine_wait_seconds(9_119) == pytest.approx(4.36, abs=0.01)
    assert policy.engine_wait_seconds(18_319) == pytest.approx(7.95, abs=0.01)
    # Below the cap, the prefill allowance is independent of the base.
    uncapped = [
        _policy(wait_seconds=base).engine_wait_seconds(9_119) - base for base in (0.3, 0.8, 2.0)
    ]
    assert all(abs(value - uncapped[0]) < 1e-9 for value in uncapped[1:])


def test_the_engine_wait_extension_is_off_until_the_staging_evidence_is_in():
    """The behaviour change is opt-in, not on by default.

    Extending the first-token wait holds a cold prompt for longer than the
    configured base, up to the ceiling. The default rate is calibrated from
    one measured model, not a fleet-wide staging result, so an operator turns
    this on only after qualifying their own traffic.
    """
    assert offload.OFFLOAD_ENGINE_WAIT_EXTENSION is False
    policy = _policy(wait_seconds=0.05)
    assert policy.engine_wait_seconds(18_319) == pytest.approx(0.05)


def test_engine_wait_extends_with_the_uncached_prefill(monkeypatch):
    """A cold prefill of a long prompt gets time proportional to the work."""
    monkeypatch.setattr(offload, "OFFLOAD_ENGINE_WAIT_EXTENSION", True)
    policy = _policy(wait_seconds=0.05)
    assert policy.engine_wait_seconds(4_096) == pytest.approx(1.65)
    assert policy.engine_wait_seconds(8_192) == pytest.approx(3.25)
    assert policy.engine_wait_seconds(16_384) == pytest.approx(6.45)


def test_engine_wait_extension_can_be_disabled_without_restarting_routing(monkeypatch):
    """Rollback restores the configured base on the next request."""
    monkeypatch.setattr(offload, "OFFLOAD_ENGINE_WAIT_EXTENSION", True)
    policy = _policy(wait_seconds=0.3)
    assert policy.engine_wait_seconds(18_319) > policy.wait_seconds
    monkeypatch.setattr(offload, "OFFLOAD_ENGINE_WAIT_EXTENSION", False)
    assert policy.engine_wait_seconds(18_319) == policy.wait_seconds


def test_a_changed_setting_reaches_the_router_through_notification(monkeypatch):
    """Turning the setting off takes effect on the next request.

    The runtime path is the configuration layer's change notification: Admin
    stores a value, ``app_config._notify()`` runs the listeners, and the next
    routing decision reads the module constant the listener refreshed. Calling
    the loader directly would let a deleted ``on_change`` registration pass
    every test while the rollback silently stopped working.
    """
    from serving.config import app_config

    values = {"ROUTING_OFFLOAD_ENGINE_WAIT_EXTENSION": "true"}
    monkeypatch.setattr(offload, "config_value", lambda name, default=None: values.get(name))
    try:
        app_config._notify()
        policy = _policy(wait_seconds=0.3)
        assert offload.OFFLOAD_ENGINE_WAIT_EXTENSION is True
        assert policy.engine_wait_seconds(18_319) > policy.wait_seconds

        # The administrator turns it off: notification restores the base wait.
        values["ROUTING_OFFLOAD_ENGINE_WAIT_EXTENSION"] = "false"
        app_config._notify()
        assert offload.OFFLOAD_ENGINE_WAIT_EXTENSION is False
        assert policy.engine_wait_seconds(18_319) == policy.wait_seconds
    finally:
        monkeypatch.setattr(offload, "config_value", lambda name, default=None: None)
        app_config._notify()


def test_fractional_engine_wait_controls_validate_and_parse(monkeypatch):
    """Admin accepts the fractional values the loader already parses."""
    from serving.config import app_config
    from serving.config.app_config_registry import static_entry

    keys = (
        "ROUTING_OFFLOAD_PREFILL_RATE_TOKENS_PER_SEC",
        "ROUTING_OFFLOAD_MAX_ENGINE_WAIT_SECONDS",
    )
    for key in keys:
        entry = static_entry(key)
        assert entry is not None and entry.type == "float"
        assert app_config._value_problem(entry, "2.5") is None
        assert app_config._value_problem(entry, "0") is not None

    monkeypatch.setattr(offload, "config_value", lambda name, default=None: "2.5")
    try:
        offload._load_engine_wait_settings()
        assert offload.OFFLOAD_PREFILL_RATE_TOKENS_PER_SEC == 2.5
        assert offload.OFFLOAD_MAX_WAIT_SECONDS == 2.5
    finally:
        monkeypatch.setattr(offload, "config_value", lambda name, default=None: None)
        offload._load_engine_wait_settings()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 2_560.0),
        ("1024", 1024.0),
        ("0", 2_560.0),
        ("-1", 2_560.0),
        ("not-a-number", 2_560.0),
    ],
)
def test_engine_wait_rate_setting_rejects_non_positive_values(monkeypatch, raw, expected):
    monkeypatch.setattr(offload, "config_value", lambda _name: raw)
    assert offload._positive_float_setting("TEST_RATE", 2_560.0) == expected


def test_engine_wait_controls_reload_from_configuration(monkeypatch):
    values = {
        "ROUTING_OFFLOAD_ENGINE_WAIT_EXTENSION": "0",
        "ROUTING_OFFLOAD_PREFILL_RATE_TOKENS_PER_SEC": "2048",
        "ROUTING_OFFLOAD_MAX_ENGINE_WAIT_SECONDS": "3",
    }
    monkeypatch.setattr(offload, "config_value", lambda name, default=None: values[name])
    offload._load_engine_wait_settings()
    try:
        assert offload.OFFLOAD_ENGINE_WAIT_EXTENSION is False
        assert offload.OFFLOAD_PREFILL_RATE_TOKENS_PER_SEC == 2048.0
        assert offload.OFFLOAD_MAX_WAIT_SECONDS == 3.0
    finally:
        monkeypatch.setattr(
            offload,
            "config_value",
            lambda name, default=None: None,
        )
        offload._load_engine_wait_settings()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # The spellings an administrator can store, each meaning what it says.
        ("0", False),
        ("1", True),
        ("false", False),
        ("FALSE", False),
        ("true", True),
        ("True", True),
        ("off", False),
        ("on", True),
        ("no", False),
        ("yes", True),
        # A value that is not a boolean is refused rather than guessed at.
        ("garbage", False),
        ("", False),
        ("  ", False),
        ("2", False),
        ("maybe", False),
        # Missing: the setting is unset, so the default applies.
        (None, False),
    ],
)
def test_the_engine_wait_extension_reads_a_boolean_setting(monkeypatch, raw, expected):
    """The extension turns on only for a stored spelling that means "on".

    Reading the stored value as "anything that is not "0" is on" made the
    stored spelling "false" -- and any value an administrator mistyped --
    switch the behaviour on. The setting is read with the repository's boolean
    parser, so "false" is off and an unusable value keeps the default.
    """
    monkeypatch.setattr(offload, "config_value", lambda _name: raw)
    assert offload._boolean_setting("TEST_EXTENSION", False) is expected


def test_the_engine_wait_extension_stays_off_for_a_malformed_value(monkeypatch):
    """A malformed value must not switch the behaviour on.

    The extension changes how long a request may hold an engine, so an
    unreadable value leaves it off: the safe direction is the one the
    deployment already runs in.
    """
    monkeypatch.setattr(offload, "config_value", lambda _name: "not-a-boolean")
    offload._load_engine_wait_settings()
    try:
        assert offload.OFFLOAD_ENGINE_WAIT_EXTENSION is False
    finally:
        monkeypatch.setattr(offload, "config_value", lambda _name: None)
        offload._load_engine_wait_settings()


def test_the_engine_wait_extension_setting_is_not_read_as_a_flag():
    """The registry entry is a plain boolean, so the console and the runtime agree.

    A flag is read as ``value != "0"``, which reads the stored spelling
    "false" as *on*. This setting gates a behaviour change, so it is declared
    as a plain boolean and the console writes the spellings the parser
    accepts.
    """
    from serving.config.app_config_registry import static_entry

    entry = static_entry("ROUTING_OFFLOAD_ENGINE_WAIT_EXTENSION")
    assert entry is not None
    assert entry.type == "bool"
    assert entry.flag is False
    assert entry.default == "false"


def test_engine_wait_is_capped_so_a_wedged_engine_still_fails_over(monkeypatch):
    """A wedged engine still fails over, within a known time.

    The extension has to be on for this to mean anything: with it off the
    wait is the flat base, and there is no ceiling to reach. The setting is
    turned on here rather than inherited from another test, so this test
    states the condition it depends on.
    """
    monkeypatch.setattr(offload, "OFFLOAD_ENGINE_WAIT_EXTENSION", True)
    policy = _policy(wait_seconds=0.05)
    assert policy.engine_wait_seconds(10_000_000) == pytest.approx(OFFLOAD_MAX_WAIT_SECONDS)
    # Monotone up to the ceiling, never past it.
    huge = policy.engine_wait_seconds(40_960_000)
    assert huge == pytest.approx(OFFLOAD_MAX_WAIT_SECONDS)


def test_engine_wait_never_shortens_a_base_wait_longer_than_the_ceiling(monkeypatch):
    """A deployment that set a wait above the ceiling keeps its own wait."""
    monkeypatch.setattr(offload, "OFFLOAD_ENGINE_WAIT_EXTENSION", True)
    policy = _policy(wait_seconds=OFFLOAD_MAX_WAIT_SECONDS * 2)
    assert policy.engine_wait_seconds(0) == pytest.approx(OFFLOAD_MAX_WAIT_SECONDS * 2)
    assert policy.engine_wait_seconds(10_000_000) == pytest.approx(OFFLOAD_MAX_WAIT_SECONDS * 2)


def test_only_gateway_queue_refusals_count_as_a_queue_wait():
    assert ended_in_gateway_queue(UpstreamQueueWaitExpired("x"))
    assert ended_in_gateway_queue(UpstreamSaturated("x"))
    assert not ended_in_gateway_queue(RuntimeError("upstream 500"))
    assert not ended_in_gateway_queue(TimeoutError())


def test_only_the_offload_deadlines_cut_an_attempt_short():
    assert abandoned_for_offload(UpstreamQueueWaitExpired("x"))
    assert abandoned_for_offload(EngineWaitExpired("m:a-api", 1.0))
    # A wait that ran to the limiter's own timeout was not cut short.
    assert not abandoned_for_offload(UpstreamSaturated("x"))
    assert not abandoned_for_offload(RuntimeError("upstream 500"))


def test_fallback_order_without_offload_is_route_order():
    a, b = object(), object()
    order = FallbackOrder([a, b])
    order.record_failure(UpstreamSaturated("x"))
    assert order.next() == (a, None)
    assert order.next() == (b, None)
    assert order.next() is None


def test_fallback_order_keeps_the_offload_route_last_after_ordinary_failures():
    a, b, off = object(), object(), object()
    order = FallbackOrder([a, off, b], off)
    order.record_failure(RuntimeError("500"))
    assert order.next() == (a, None)
    order.record_failure(RuntimeError("500"))
    assert order.next() == (b, None)
    order.record_failure(RuntimeError("500"))
    assert order.next() == (off, OFFLOAD_LAST_RESORT)
    assert order.next() is None


def test_fallback_order_jumps_to_the_offload_route_after_a_queue_wait():
    a, b, off = object(), object(), object()
    order = FallbackOrder([a, b], off)
    order.record_failure(UpstreamQueueWaitExpired("x"))
    assert order.next() == (off, OFFLOAD_QUEUE_WAIT)
    assert order.offload_pending is None
    # Handed out once: a later queue wait has nothing left to jump to.
    order.record_failure(UpstreamQueueWaitExpired("x"))
    assert order.next() == (a, None)
    assert order.next() == (b, None)
    assert order.next() is None


@pytest.mark.parametrize(
    ("cut_short", "reason"),
    [
        (UpstreamQueueWaitExpired("x"), OFFLOAD_QUEUE_WAIT),
        (EngineWaitExpired("m:primary-api", 1.0), OFFLOAD_ENGINE_WAIT),
    ],
    ids=["queue-wait", "engine-wait"],
)
def test_fallback_order_retries_a_route_cut_short_for_the_offload_route_last(cut_short, reason):
    primary, b, off = object(), object(), object()
    order = FallbackOrder([b], off)
    order.record_failure(cut_short, primary)
    assert order.next() == (off, reason)
    order.record_failure(RuntimeError("503"), off)
    assert order.next() == (b, None)
    order.record_failure(RuntimeError("502"), b)
    assert order.next() == (primary, None)
    assert order.next() is None


def test_fallback_order_retries_only_a_route_that_was_cut_short():
    primary, b, off = object(), object(), object()
    order = FallbackOrder([b], off)
    # Ran to the limiter's own acquire timeout: waited as long as it ever would.
    order.record_failure(UpstreamSaturated("x"), primary)
    assert order.next() == (off, OFFLOAD_QUEUE_WAIT)
    order.record_failure(RuntimeError("503"), off)
    assert order.next() == (b, None)
    order.record_failure(RuntimeError("502"), b)
    assert order.next() is None


def test_fallback_order_retries_a_route_at_most_once():
    """Whatever the retry raises, the request does not cycle back to the route."""
    primary, off = object(), object()
    order = FallbackOrder([], off)
    order.record_failure(EngineWaitExpired("m:primary-api", 1.0), primary)
    assert order.next() == (off, OFFLOAD_ENGINE_WAIT)
    order.record_failure(RuntimeError("503"), off)
    assert order.next() == (primary, None)
    order.record_failure(EngineWaitExpired("m:primary-api", 1.0), primary)
    assert order.next() is None


def test_fallback_order_retries_a_route_cut_short_for_an_offload_route_since_gone():
    """The request left that route's queue for an offload route it no longer has."""
    primary, b = object(), object()
    order = FallbackOrder([b])
    order.record_failure(EngineWaitExpired("m:primary-api", 1.0), primary)
    assert order.next() == (b, None)
    assert order.next() == (primary, None)
    assert order.next() is None


# ----------------------------------------------------------------- selection


def test_selection_never_draws_the_offload_route_while_another_is_admissible(monkeypatch):
    monkeypatch.setattr("random.random", __import__("random").Random(7).random)
    ordinary = _SlotAdapter("ordinary")
    offload = _SlotAdapter("reserved", route_id="offload")
    # Weighted almost entirely toward the offload route: without the reservation
    # nearly every draw would land on it.
    router = _router([(ordinary, 0.01), (offload, 100.0)], _policy())

    picks = {router.select_adapter(MODEL).config.provider for _ in range(500)}

    assert picks == {"ordinary"}


def test_selection_falls_back_to_the_offload_route_when_nothing_else_is_admissible():
    ordinary = _SlotAdapter("ordinary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(ordinary, 1.0), (offload, 1.0)], _policy())
    for _ in range(10):
        router.endpoint_health_registry.record_failure("m:ordinary-api", reason="test")

    assert router.select_adapter(MODEL) is offload


def test_a_policy_naming_no_route_changes_nothing(monkeypatch):
    monkeypatch.setattr("random.random", __import__("random").Random(3).random)
    a = _SlotAdapter("a")
    b = _SlotAdapter("b")
    router = _router([(a, 1.0), (b, 1.0)], _policy(route_id="gone"))

    picks = {router.select_adapter(MODEL).config.provider for _ in range(200)}

    assert picks == {"a", "b"}


def test_an_offload_route_weighted_to_zero_is_not_an_offload_route():
    ordinary = _SlotAdapter("ordinary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(ordinary, 1.0), (offload, 0.0)], _policy())
    for _ in range(10):
        router.endpoint_health_registry.record_failure("m:ordinary-api", reason="test")

    with pytest.raises(AllCircuitsOpenError):
        router.select_adapter(MODEL)


def test_eligible_adapters_lists_the_offload_route_last():
    offload = _SlotAdapter("reserved", route_id="offload")
    a = _SlotAdapter("a")
    b = _SlotAdapter("b")
    router = _router([(offload, 1.0), (a, 1.0), (b, 1.0)], _policy())

    eligible = [adapter for adapter, _weight in router.eligible_adapters(MODEL)]

    assert eligible == [a, b, offload]


def test_a_broken_policy_source_routes_without_offload():
    a = _SlotAdapter("a", route_id="offload")
    router = _router([(a, 1.0)], source=_BrokenPolicies())

    assert router.select_adapter(MODEL) is a


# ---------------------------------------------------------- non-streaming


async def test_a_request_queued_past_the_wait_is_sent_to_the_offload_route(limiter):
    primary = _SlotAdapter("primary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=0.05))
    held = await _saturate(limiter, primary)

    started = time.monotonic()
    resp = await router.chat_completion(MODEL, MESSAGES)

    assert time.monotonic() - started < 5.0
    assert resp["choices"][0]["message"]["content"] == "reserved"
    routing = resp["_routing"]
    assert routing["offload"] == OFFLOAD_QUEUE_WAIT
    assert routing["fallback"] is True
    assert routing["endpoint_id"] == "m:reserved-api"
    # The block's own route is the offload route: nothing else to name.
    assert "offload_endpoint_id" not in routing
    assert [attempt["error_type"] for attempt in routing["failed_attempts"]] == [
        "UpstreamQueueWaitExpired"
    ]
    # The queued attempt was never sent, so the endpoint keeps its circuit.
    assert router.endpoint_health_registry.allow_request("m:primary-api")
    held.release(status_code=200)


async def test_only_ordinary_attempts_are_armed_with_the_queue_deadline(limiter):
    primary = _SlotAdapter("primary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=0.05))
    held = await _saturate(limiter, primary)

    before = time.monotonic()
    await router.chat_completion(MODEL, MESSAGES)

    (primary_deadline,) = primary.deadlines
    assert isinstance(primary_deadline, float)
    assert before < primary_deadline <= time.monotonic() + 0.05
    # The offload attempt queues normally: None, not the primary's leftover.
    assert offload.deadlines == [None]
    held.release(status_code=200)


async def test_a_queue_wait_jumps_the_offload_route_ahead_of_the_other_routes(limiter):
    primary = _SlotAdapter("primary")
    sibling = _SlotAdapter("sibling")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (sibling, 1.0), (offload, 1.0)], _policy())
    held = await _saturate(limiter, primary)

    resp = await router.chat_completion(MODEL, MESSAGES)

    assert resp["_routing"]["offload"] == OFFLOAD_QUEUE_WAIT
    assert sibling.calls == 0
    held.release(status_code=200)


async def test_an_ordinary_failure_walks_the_route_before_the_offload_route(limiter):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    sibling = _SlotAdapter("sibling")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (sibling, 1.0), (offload, 1.0)], _policy())

    resp = await router.chat_completion(MODEL, MESSAGES)

    assert resp["choices"][0]["message"]["content"] == "sibling"
    assert "offload" not in resp["_routing"]
    assert offload.calls == 0
    # The sibling could still have offloaded, so it was armed too.
    assert isinstance(sibling.deadlines[0], float)


async def test_the_offload_route_is_the_last_resort_when_every_route_fails(limiter):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    sibling = _SlotAdapter("sibling", fail_with=RuntimeError("upstream 502"))
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (sibling, 1.0), (offload, 1.0)], _policy())

    resp = await router.chat_completion(MODEL, MESSAGES)

    assert resp["choices"][0]["message"]["content"] == "reserved"
    assert resp["_routing"]["offload"] == OFFLOAD_LAST_RESORT
    assert [attempt["endpoint_id"] for attempt in resp["_routing"]["failed_attempts"]] == [
        "m:primary-api",
        "m:sibling-api",
    ]


async def test_a_queue_wait_on_a_fallback_attempt_also_offloads(limiter):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    sibling = _SlotAdapter("sibling")
    other = _SlotAdapter("other")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router(
        [(primary, 1.0), (sibling, 1.0), (other, 1.0), (offload, 1.0)],
        _policy(wait_seconds=0.05),
    )
    held = await _saturate(limiter, sibling)

    resp = await router.chat_completion(MODEL, MESSAGES)

    assert resp["_routing"]["offload"] == OFFLOAD_QUEUE_WAIT
    assert other.calls == 0
    held.release(status_code=200)


async def test_the_limiters_own_timeout_offloads_too(limiter):
    """A wait longer than the acquire timeout still ends in a slotless queue."""
    short = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=0.05)
    reset_upstream_limiter(short)
    primary = _SlotAdapter("primary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=60.0))
    held = await _saturate(short, primary)

    resp = await router.chat_completion(MODEL, MESSAGES)

    assert resp["_routing"]["offload"] == OFFLOAD_QUEUE_WAIT
    assert resp["_routing"]["failed_attempts"][0]["error_type"] == "UpstreamSaturated"
    held.release(status_code=200)


async def test_a_primary_chosen_as_last_resort_says_so(limiter):
    ordinary = _SlotAdapter("ordinary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(ordinary, 1.0), (offload, 1.0)], _policy())
    for _ in range(10):
        router.endpoint_health_registry.record_failure("m:ordinary-api", reason="test")

    resp = await router.chat_completion(MODEL, MESSAGES)

    assert resp["choices"][0]["message"]["content"] == "reserved"
    assert resp["_routing"]["offload"] == OFFLOAD_LAST_RESORT
    assert offload.deadlines == [None]


async def test_without_a_policy_nothing_is_armed(limiter):
    a = _SlotAdapter("a")
    b = _SlotAdapter("b")
    router = _router([(a, 1.0), (b, 1.0)])

    resp = await router.chat_completion(MODEL, MESSAGES)

    assert "offload" not in resp["_routing"]
    assert a.deadlines == [None]


async def test_a_pinned_request_never_offloads(limiter):
    short = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=0.05)
    reset_upstream_limiter(short)
    primary = _SlotAdapter("primary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=0.01))
    held = await _saturate(short, primary)

    with pytest.raises(UpstreamSaturated) as excinfo:
        await router.chat_completion(
            MODEL,
            MESSAGES,
            routing_options=RoutingRequestOptions(pin_provider="m:primary-api"),
        )

    # It waited out the limiter's timeout, not the offload wait.
    assert not isinstance(excinfo.value, UpstreamQueueWaitExpired)
    assert primary.deadlines == [None]
    assert offload.calls == 0
    held.release(status_code=200)


async def test_a_caller_that_owns_the_order_gets_no_deadline(limiter):
    short = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=0.05)
    reset_upstream_limiter(short)
    primary = _SlotAdapter("primary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=0.01))
    held = await _saturate(short, primary)

    with pytest.raises(UpstreamSaturated):
        await router.chat_completion(
            MODEL,
            MESSAGES,
            routing_options=RoutingRequestOptions(allow_fallback=False),
        )

    assert primary.deadlines == [None]
    assert offload.calls == 0
    held.release(status_code=200)


async def test_no_deadline_while_the_offload_routes_circuit_is_open(limiter):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    sibling = _SlotAdapter("sibling")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (sibling, 1.0), (offload, 1.0)], _policy())
    for _ in range(10):
        router.endpoint_health_registry.record_failure("m:reserved-api", reason="test")

    resp = await router.chat_completion(MODEL, MESSAGES)

    # Leaving a queue for a route that would refuse the request gains nothing.
    assert primary.deadlines == [None]
    assert sibling.deadlines == [None]
    assert resp["choices"][0]["message"]["content"] == "sibling"


def _pro_only_offload() -> OpenAICompatAdapter:
    """A real offload route whose only key is reserved for pro callers and up.

    A real adapter rather than a fake, so the question the router asks is the one
    its key pool answers when the request is sent.
    """
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider="reserved",
            base_url="https://reserved.example/v1",
            api_keys=["pro-only-key"],
            endpoint_id=f"{MODEL}:reserved-api",
            route_metadata={"route_id": "offload"},
        )
    )
    adapter._key_pool.set_key_min_role("pro-only-key", "pro")
    return adapter


@pytest.mark.parametrize(
    ("role", "armed"),
    [("free", False), ("pro", True), ("admin", True), (None, True)],
)
async def test_a_deadline_is_armed_only_for_a_caller_the_offload_route_can_serve(
    limiter, role, armed
):
    primary = _SlotAdapter("primary")
    router = _router([(primary, 1.0), (_pro_only_offload(), 1.0)], _policy())

    with req_ctx.push(**{req_ctx.USER_ROLE: role}):
        resp = await router.chat_completion(MODEL, MESSAGES)

    assert resp["choices"][0]["message"]["content"] == "primary"
    (deadline,) = primary.deadlines
    # A caller with no role is internal (a probe, a warmup) and may use any key.
    assert isinstance(deadline, float) is armed


async def test_a_caller_the_offload_route_holds_no_key_for_keeps_its_place_in_line(limiter):
    """It waits for its own route's slot instead of being sent where it is refused."""
    primary = _SlotAdapter("primary")
    router = _router([(primary, 1.0), (_pro_only_offload(), 1.0)], _policy(wait_seconds=0.05))
    held = await _saturate(limiter, primary)
    asyncio.get_running_loop().call_later(0.2, lambda: held.release(status_code=200))

    with req_ctx.push(**{req_ctx.USER_ROLE: "free"}):
        resp = await router.chat_completion(MODEL, MESSAGES)

    assert resp["choices"][0]["message"]["content"] == "primary"
    assert primary.calls == 1
    assert primary.deadlines == [None]
    assert "offload" not in resp["_routing"]


async def test_an_offload_route_outside_the_dispatch_scope_is_not_used(limiter):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (offload, 1.0)], _policy())

    with pytest.raises(RuntimeError, match="upstream 500"):
        await router.chat_completion(
            MODEL,
            MESSAGES,
            routing_options=RoutingRequestOptions(endpoint_scope=frozenset({"m:primary-api"})),
        )

    assert primary.deadlines == [None]
    assert offload.calls == 0


async def test_an_alias_uses_the_canonical_models_policy(limiter):
    primary = _SlotAdapter("primary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = FixedRouter(offload_policy_resolver=_Policies({MODEL: _policy()}))
    router.register_route(MODEL, [(primary, 1.0), (offload, 1.0)], aliases=["m-alias"])
    held = await _saturate(limiter, primary)

    resp = await router.chat_completion("m-alias", MESSAGES)

    assert resp["_routing"]["offload"] == OFFLOAD_QUEUE_WAIT
    held.release(status_code=200)


async def test_a_queue_wait_keeps_the_endpoints_prefill_hints(limiter, monkeypatch):
    primary = _SlotAdapter("primary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (offload, 1.0)], _policy())
    forgotten: list[str] = []
    monkeypatch.setattr(router.prefill_load, "forget_endpoint", forgotten.append)
    held = await _saturate(limiter, primary)

    await router.chat_completion(MODEL, MESSAGES)

    assert forgotten == []
    held.release(status_code=200)


async def test_a_real_failure_still_forgets_the_endpoints_prefill_hints(limiter, monkeypatch):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (offload, 1.0)], _policy())
    forgotten: list[str] = []
    monkeypatch.setattr(router.prefill_load, "forget_endpoint", forgotten.append)

    await router.chat_completion(MODEL, MESSAGES)

    assert forgotten == ["m:primary-api"]


async def test_a_local_route_never_queues_so_never_offloads(limiter):
    local = _SlotAdapter("local", local=True)
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(local, 1.0), (offload, 1.0)], _policy())
    # Two requests at once against a one-slot limit: a remote route would queue
    # the second. The limiter exempts local servers, so both are served locally.
    first, second = await asyncio.gather(
        router.chat_completion(MODEL, MESSAGES),
        router.chat_completion(MODEL, MESSAGES),
    )

    assert {first["choices"][0]["message"]["content"]} == {"local"}
    assert {second["choices"][0]["message"]["content"]} == {"local"}
    assert offload.calls == 0


# --------------------------------------------------------------- streaming


async def _collect(stream) -> list[str]:
    return [chunk async for chunk in stream]


def _content(chunks: list[str]) -> str:
    import json

    text = ""
    for chunk in chunks:
        payload = json.loads(chunk.removeprefix("data: ").strip())
        for choice in payload.get("choices") or []:
            text += (choice.get("delta") or {}).get("content") or ""
    return text


def _routing_chunks(chunks: list[str]) -> list[dict[str, Any]]:
    import json

    blocks = []
    for chunk in chunks:
        payload = json.loads(chunk.removeprefix("data: ").strip())
        if "_routing" in payload:
            blocks.append(payload["_routing"])
    return blocks


async def test_a_queued_stream_is_sent_to_the_offload_route(limiter):
    primary = _SlotAdapter("primary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=0.05))
    held = await _saturate(limiter, primary)

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _content(chunks) == "reserved"
    first_attempt, offload_attempt = _routing_chunks(chunks)
    assert "offload" not in first_attempt
    assert offload_attempt["offload"] == OFFLOAD_QUEUE_WAIT
    assert "offload_endpoint_id" not in offload_attempt
    assert offload_attempt["fallback"] is True
    assert offload_attempt["failed_attempts"][0]["error_type"] == "UpstreamQueueWaitExpired"
    assert isinstance(primary.deadlines[0], float)
    assert offload.deadlines == [None]
    held.release(status_code=200)


async def test_a_stream_uses_the_offload_route_as_the_last_resort(limiter):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    sibling = _SlotAdapter("sibling", fail_with=RuntimeError("upstream 502"))
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (sibling, 1.0), (offload, 1.0)], _policy())

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _content(chunks) == "reserved"
    assert _routing_chunks(chunks)[-1]["offload"] == OFFLOAD_LAST_RESORT


async def test_a_stream_chosen_as_last_resort_marks_its_first_routing_chunk(limiter):
    ordinary = _SlotAdapter("ordinary")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(ordinary, 1.0), (offload, 1.0)], _policy())
    for _ in range(10):
        router.endpoint_health_registry.record_failure("m:ordinary-api", reason="test")

    chunks = await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    assert _content(chunks) == "reserved"
    assert _routing_chunks(chunks)[0]["offload"] == OFFLOAD_LAST_RESORT


# ---------------------------------------------------- context-window refusals


class _TooLong(RuntimeError):
    """An upstream refusing the prompt as too long for its window, worded as SGLang does."""

    status_code = 400

    def __init__(self, window: int) -> None:
        super().__init__(
            f"The input (20000 tokens) is longer than the model's context length ({window} tokens)."
        )


_PATHS = pytest.mark.parametrize("stream", [True, False], ids=["stream", "chat"])


async def _dispatch(router: FixedRouter, *, stream: bool) -> Any:
    if stream:
        return await _collect(router.stream_chat_completion(MODEL, MESSAGES))
    return await router.chat_completion(MODEL, MESSAGES)


@_PATHS
async def test_an_offload_route_too_narrow_for_a_refused_prompt_is_not_sent_it(limiter, stream):
    """The context-window skip covers the offload route like any other fallback."""
    refusal = _TooLong(8192)
    primary = _SlotAdapter("primary", fail_with=refusal, context_length=8192)
    offload = _SlotAdapter("reserved", route_id="offload", context_length=8192)
    router = _router([(primary, 1.0), (offload, 1.0)], _policy())

    with pytest.raises(_TooLong) as exc_info:
        await _dispatch(router, stream=stream)

    assert exc_info.value is refusal
    assert offload.calls == 0


@_PATHS
async def test_a_wider_offload_route_is_still_the_last_resort_for_a_refused_prompt(limiter, stream):
    primary = _SlotAdapter("primary", fail_with=_TooLong(8192), context_length=8192)
    sibling = _SlotAdapter("sibling", context_length=8192)
    offload = _SlotAdapter("reserved", route_id="offload", context_length=32768)
    router = _router([(primary, 1.0), (sibling, 1.0), (offload, 1.0)], _policy())

    result = await _dispatch(router, stream=stream)

    assert sibling.calls == 0
    assert offload.calls == 1
    if stream:
        assert _content(result) == "reserved"
        assert _routing_chunks(result)[-1]["offload"] == OFFLOAD_LAST_RESORT
    else:
        assert result["_routing"]["offload"] == OFFLOAD_LAST_RESORT


@_PATHS
@pytest.mark.parametrize(
    ("offload_window", "armed"),
    [(8192, False), (65536, True)],
    ids=["offload-cannot-fit", "offload-can-fit"],
)
async def test_a_fallback_is_armed_only_if_the_offload_route_could_fit_the_prompt(
    limiter, stream, offload_window, armed
):
    """Leaving the queue for an offload route the walk would pass over only wastes the wait."""
    primary = _SlotAdapter("primary", fail_with=_TooLong(8192), context_length=8192)
    wide = _SlotAdapter("wide", context_length=65536)
    offload = _SlotAdapter("reserved", route_id="offload", context_length=offload_window)
    router = _router([(primary, 1.0), (wide, 1.0), (offload, 1.0)], _policy())

    result = await _dispatch(router, stream=stream)

    if stream:
        assert _content(result) == "wide"
    else:
        assert result["choices"][0]["message"]["content"] == "wide"
    # Nothing had refused the prompt when the primary was dispatched.
    assert isinstance(primary.deadlines[0], float)
    (deadline,) = wide.deadlines
    if armed:
        assert isinstance(deadline, float)
    else:
        assert deadline is None


# ----------------------------------------------------------- failed offloads
#
# The error a failed request raises carries the routing block its log keeps.
# That block describes the route whose error is reported -- usually the
# primary's -- so a request that was offloaded and failed says so with the
# success path's ``offload`` reason and the offload route's endpoint.


class _BreaksMidStream(_SlotAdapter):
    """Stream the first chunk of an answer, then fail."""

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[str, None]:
        self._record()
        async with upstream_slot(self.config.provider, KEY, base_url=self.config.base_url):
            yield self.format_stream_chunk(content=self.config.provider, model=MODEL)
            raise RuntimeError("upstream reset mid-stream")


def _attempted(routing: dict[str, Any]) -> list[str]:
    return [attempt["endpoint_id"] for attempt in routing["failed_attempts"]]


@pytest.fixture
def short_limiter():
    """``limiter`` with an acquire timeout a retried attempt runs out of within a test."""
    installed = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=0.3)
    reset_upstream_limiter(installed)
    yield installed
    reset_upstream_limiter()


@_PATHS
async def test_a_request_the_offload_route_failed_is_still_marked_offloaded(short_limiter, stream):
    primary = _SlotAdapter("primary")
    offload = _SlotAdapter("reserved", route_id="offload", fail_with=RuntimeError("upstream 500"))
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=0.05))
    held = await _saturate(short_limiter, primary)

    with pytest.raises(UpstreamSaturated) as caught:
        await _dispatch(router, stream=stream)

    # The primary's retry ran out of the limiter's own timeout. Its answer is the
    # error reported, not the queue wait that cut its first attempt short, and
    # its block says where the request went in between and why.
    assert type(caught.value) is UpstreamSaturated
    routing = caught.value._routing
    assert routing["endpoint_id"] == "m:primary-api"
    assert "fallback" not in routing
    assert routing["offload"] == OFFLOAD_QUEUE_WAIT
    assert routing["offload_endpoint_id"] == "m:reserved-api"
    assert _attempted(routing) == ["m:primary-api", "m:reserved-api", "m:primary-api"]
    held.release(status_code=200)


@_PATHS
async def test_a_last_resort_that_fails_too_is_still_marked_offloaded(limiter, stream):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    sibling = _SlotAdapter("sibling", fail_with=RuntimeError("upstream 502"))
    offload = _SlotAdapter("reserved", route_id="offload", fail_with=RuntimeError("upstream 503"))
    router = _router([(primary, 1.0), (sibling, 1.0), (offload, 1.0)], _policy())

    with pytest.raises(RuntimeError, match="upstream 500") as caught:
        await _dispatch(router, stream=stream)

    routing = caught.value._routing
    assert routing["endpoint_id"] == "m:primary-api"
    assert routing["offload"] == OFFLOAD_LAST_RESORT
    assert routing["offload_endpoint_id"] == "m:reserved-api"
    assert _attempted(routing) == ["m:primary-api", "m:sibling-api", "m:reserved-api"]


@_PATHS
async def test_a_route_tried_after_a_failed_offload_route_keeps_the_mark(short_limiter, stream):
    """Offloaded is where the request was sent, whichever route failed last."""
    primary = _SlotAdapter("primary")
    sibling = _SlotAdapter("sibling", fail_with=RuntimeError("upstream 502"))
    offload = _SlotAdapter("reserved", route_id="offload", fail_with=RuntimeError("upstream 503"))
    router = _router([(primary, 1.0), (sibling, 1.0), (offload, 1.0)], _policy(wait_seconds=0.05))
    held = await _saturate(short_limiter, primary)

    with pytest.raises(UpstreamSaturated) as caught:
        await _dispatch(router, stream=stream)

    routing = caught.value._routing
    # The primary's retry comes last, after the routes the request had not tried.
    assert _attempted(routing) == [
        "m:primary-api",
        "m:reserved-api",
        "m:sibling-api",
        "m:primary-api",
    ]
    assert routing["offload"] == OFFLOAD_QUEUE_WAIT
    assert routing["offload_endpoint_id"] == "m:reserved-api"
    held.release(status_code=200)


@_PATHS
async def test_a_primary_chosen_as_last_resort_that_fails_is_marked_offloaded(limiter, stream):
    ordinary = _SlotAdapter("ordinary")
    offload = _SlotAdapter("reserved", route_id="offload", fail_with=RuntimeError("upstream 503"))
    router = _router([(ordinary, 1.0), (offload, 1.0)], _policy())
    for _ in range(10):
        router.endpoint_health_registry.record_failure("m:ordinary-api", reason="test")

    with pytest.raises(RuntimeError, match="upstream 503") as caught:
        await _dispatch(router, stream=stream)

    routing = caught.value._routing
    assert routing["endpoint_id"] == "m:reserved-api"
    assert routing["offload"] == OFFLOAD_LAST_RESORT
    assert routing["offload_endpoint_id"] == "m:reserved-api"
    assert ordinary.calls == 0


@_PATHS
async def test_a_failure_that_never_reached_the_offload_route_is_not_marked(limiter, stream):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    sibling = _SlotAdapter("sibling", fail_with=RuntimeError("upstream 502"))
    router = _router([(primary, 1.0), (sibling, 1.0)], _policy())

    with pytest.raises(RuntimeError, match="upstream 500") as caught:
        await _dispatch(router, stream=stream)

    routing = caught.value._routing
    assert "offload" not in routing
    assert "offload_endpoint_id" not in routing


async def test_an_offload_route_that_breaks_mid_stream_is_marked_offloaded(limiter):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    offload = _BreaksMidStream("reserved", route_id="offload")
    router = _router([(primary, 1.0), (offload, 1.0)], _policy())

    chunks: list[str] = []
    with pytest.raises(RuntimeError, match="mid-stream") as caught:
        async for chunk in router.stream_chat_completion(MODEL, MESSAGES):
            chunks.append(chunk)

    # Committed to the offload route: no other route was spliced in, and the
    # error names the route the client got its bytes from.
    assert _content(chunks) == "reserved"
    routing = caught.value._routing
    assert routing["endpoint_id"] == "m:reserved-api"
    assert routing["fallback"] is True
    assert routing["offload"] == OFFLOAD_LAST_RESORT
    assert routing["offload_endpoint_id"] == "m:reserved-api"
    assert _attempted(routing) == ["m:primary-api", "m:reserved-api"]


async def test_a_fallback_that_breaks_mid_stream_is_named_on_its_error(limiter):
    """The block the primary gets for the same re-raise, without an offload mark."""
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    sibling = _BreaksMidStream("sibling")
    router = _router([(primary, 1.0), (sibling, 1.0)])

    with pytest.raises(RuntimeError, match="mid-stream") as caught:
        await _collect(router.stream_chat_completion(MODEL, MESSAGES))

    routing = caught.value._routing
    assert routing["provider"] == "sibling"
    assert routing["endpoint_id"] == "m:sibling-api"
    assert routing["fallback"] is True
    assert _attempted(routing) == ["m:primary-api", "m:sibling-api"]
    assert "offload" not in routing


# ------------------------------------------ an offload another route served
#
# The offload route failed and a later route served the request. It was still
# offloaded, so the response says so and names the offload route.


def _served_routing(result: Any, *, stream: bool) -> dict[str, Any]:
    """The routing block the request's log keeps: a stream's is its last chunk's."""
    return _routing_chunks(result)[-1] if stream else result["_routing"]


@_PATHS
async def test_a_route_serving_after_the_offload_route_failed_marks_the_offload(limiter, stream):
    primary = _SlotAdapter("primary")
    sibling = _SlotAdapter("sibling")
    offload = _SlotAdapter("reserved", route_id="offload", fail_with=RuntimeError("upstream 503"))
    router = _router([(primary, 1.0), (sibling, 1.0), (offload, 1.0)], _policy(wait_seconds=0.05))
    held = await _saturate(limiter, primary)

    result = await _dispatch(router, stream=stream)

    if stream:
        assert _content(result) == "sibling"
    else:
        assert result["choices"][0]["message"]["content"] == "sibling"
    routing = _served_routing(result, stream=stream)
    assert routing["endpoint_id"] == "m:sibling-api"
    assert routing["fallback"] is True
    assert routing["offload"] == OFFLOAD_QUEUE_WAIT
    assert routing["offload_endpoint_id"] == "m:reserved-api"
    assert _attempted(routing) == ["m:primary-api", "m:reserved-api"]
    held.release(status_code=200)


@_PATHS
async def test_a_route_serving_after_an_ordinary_failure_is_not_marked(limiter, stream):
    primary = _SlotAdapter("primary", fail_with=RuntimeError("upstream 500"))
    sibling = _SlotAdapter("sibling")
    offload = _SlotAdapter("reserved", route_id="offload")
    router = _router([(primary, 1.0), (sibling, 1.0), (offload, 1.0)], _policy())

    result = await _dispatch(router, stream=stream)

    routing = _served_routing(result, stream=stream)
    assert routing["endpoint_id"] == "m:sibling-api"
    assert "offload" not in routing
    assert "offload_endpoint_id" not in routing
    assert offload.calls == 0


# ------------------------------------------ a route cut short for the offload
#
# An attempt cut short for the offload route got no answer from its route. When
# the offload route fails too, the request goes back to that route once, after
# everything else, and waits there as long as it needs.


class _FreesThenFails(_SlotAdapter):
    """An offload route that fails, first freeing ``frees``: another route's held slot."""

    frees: Any = None

    def _record(self) -> None:
        super()._record()
        self.frees.release(status_code=200)


@_PATHS
async def test_a_primary_cut_short_serves_its_retry_when_the_offload_route_fails(limiter, stream):
    primary = _SlotAdapter("primary")
    offload = _FreesThenFails(
        "reserved", route_id="offload", fail_with=RuntimeError("upstream 503")
    )
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=0.05))
    offload.frees = await _saturate(limiter, primary)

    result = await _dispatch(router, stream=stream)

    if stream:
        assert _content(result) == "primary"
    else:
        assert result["choices"][0]["message"]["content"] == "primary"
    # Armed the first time; the retry had nowhere left to go, so it waited.
    first, retry = primary.deadlines
    assert isinstance(first, float)
    assert retry is None
    routing = _served_routing(result, stream=stream)
    assert routing["endpoint_id"] == "m:primary-api"
    assert routing["offload"] == OFFLOAD_QUEUE_WAIT
    assert routing["offload_endpoint_id"] == "m:reserved-api"
    assert _attempted(routing) == ["m:primary-api", "m:reserved-api"]


@_PATHS
async def test_a_wait_that_ran_to_the_acquire_timeout_is_not_retried(limiter, stream):
    """It waited as long as it would have with no offload route: nothing was cut short."""
    short = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=0.05)
    reset_upstream_limiter(short)
    primary = _SlotAdapter("primary")
    offload = _SlotAdapter("reserved", route_id="offload", fail_with=RuntimeError("upstream 503"))
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=60.0))
    held = await _saturate(short, primary)

    with pytest.raises(UpstreamSaturated) as caught:
        await _dispatch(router, stream=stream)

    assert type(caught.value) is UpstreamSaturated
    assert primary.calls == 1
    assert _attempted(caught.value._routing) == ["m:primary-api", "m:reserved-api"]
    held.release(status_code=200)


@_PATHS
async def test_a_primary_holding_the_half_open_probe_is_let_through_for_its_retry(limiter, stream):
    """The request's claim on the primary goes back before its retry claims afresh."""
    primary = _SlotAdapter("primary")
    offload = _FreesThenFails(
        "reserved", route_id="offload", fail_with=RuntimeError("upstream 503")
    )
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=0.05))
    registry = router.endpoint_health_registry
    registry.ensure("m:primary-api")
    circuit = registry._circuits["m:primary-api"]
    circuit.cooldown_seconds = 30
    circuit.state = _CircuitState.OPEN
    circuit.last_opened = time.perf_counter() - 31
    offload.frees = await _saturate(limiter, primary)

    result = await _dispatch(router, stream=stream)

    if stream:
        assert _content(result) == "primary"
    else:
        assert result["choices"][0]["message"]["content"] == "primary"
    assert primary.calls == 2
    # The retry was the probe, and its answer closed the circuit.
    assert circuit.state == _CircuitState.CLOSED


class _ReplacedMidRequest(_SlotAdapter):
    """A primary an admin edit replaces while its first attempt waits, failing its retry.

    The replacement keeps the endpoint id, so only the adapter tells the
    original's retry apart from it.
    """

    router: Any = None
    replacement: Any = None
    offload: Any = None

    def _record(self) -> None:
        super()._record()
        if self.calls == 1:
            self.router.register_route(MODEL, [(self.replacement, 1.0), (self.offload, 1.0)])
        else:
            self.fail_with = RuntimeError("retry 503")


@_PATHS
async def test_a_retry_is_told_apart_from_a_route_that_replaced_it_mid_request(limiter, stream):
    """The original's retry is what the request reports, not its replacement's error."""
    primary = _ReplacedMidRequest("primary")
    offload = _FreesThenFails(
        "reserved", route_id="offload", fail_with=RuntimeError("upstream 503")
    )
    replacement = _SlotAdapter("primary", fail_with=RuntimeError("replacement 502"))
    router = _router([(primary, 1.0), (offload, 1.0)], _policy(wait_seconds=0.05))
    primary.router, primary.replacement, primary.offload = router, replacement, offload
    offload.frees = await _saturate(limiter, primary)

    with pytest.raises(RuntimeError, match="retry 503") as caught:
        await _dispatch(router, stream=stream)

    routing = caught.value._routing
    assert routing["endpoint_id"] == "m:primary-api"
    assert "fallback" not in routing
    # The replacement was tried as an ordinary fallback, before the retry.
    assert replacement.calls == 1
    assert primary.calls == 2
    assert _attempted(routing) == [
        "m:primary-api",
        "m:reserved-api",
        "m:primary-api",
        "m:primary-api",
    ]
