"""One caller cannot open a circuit that is serving everybody else.

Regression for a production report. Every caller of ``deepseek-v4-flash`` got

    AllCircuitsOpenError: No admissible route for model deepseek-v4-flash:
    deepseek-v4-flash:local-8003=circuit_open, deepseek-v4-flash:deepseek-api=weight_0,
    deepseek-v4-flash:ollama-api=weight_0, deepseek-v4-flash:staging-api=weight_0

while one caller kept sending requests the model's endpoint failed on. With the
remote routes at weight 0 the local endpoint was the model's only live route, so
three failures from that one caller opened its circuit and took the model away
from everyone; and the same caller's next retry took the half-open probe, failed
it, and opened the circuit again.

A breaker cannot tell from one failure whether the endpoint broke or the request
did, but it can tell callers apart: an endpoint that served other callers after
failing one, and then fails that one again, has said something about that
caller. A success from *before* the failure says nothing of the kind -- an
outage that starts right after it serves nobody -- so it excuses nothing.

That left the quiet endpoint: with nobody else being served, the same caller's
three retries still opened the circuit. Nor, then, can one caller open a circuit
on its own: its failures count, and run up the streak, but the circuit opens
only once a failure from somebody else joins them -- or one no request could
have caused, such as a refused connection.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey

from routing import endpoint_health
from routing.endpoint_health import EndpointHealthRegistry, _CircuitState
from routing.protocols import RoutingRequestOptions
from routing.routers import AllCircuitsOpenError, FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.observability.alerts import reset_dedupe_state, reset_transition_state
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import Callable

_MODEL = "deepseek-v4-flash"
_LOCAL = f"{_MODEL}:local-8003"
_MESSAGES = [{"role": "user", "content": "hello"}]


class _StatusError(Exception):
    """Adapter exception carrying an upstream HTTP status (aiohttp uses .status)."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


class _Clock:
    """The monotonic clock caller attribution reads, advanced by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shipped thresholds, spelled out so a changed default cannot hide here."""
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "3")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.7")
    monkeypatch.setenv("CIRCUIT_CALLER_WINDOW_SECONDS", "60")
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    reset_transition_state()
    reset_dedupe_state()
    with patch("serving.observability.alerts.alert_slack", new=AsyncMock()):
        yield
    reset_transition_state()
    reset_dedupe_state()
    for task in list(endpoint_health._ALERT_TASKS):
        task.cancel()
    endpoint_health._ALERT_TASKS.clear()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(endpoint_health, "_monotonic", fake)
    return fake


def _as(caller: str | None, key: int = 1):
    """Run as ``caller``, by its API key number ``key``: what every inference surface publishes."""
    if caller is None:
        return req_ctx.push(affinity_key=None, user_id=None, user_name=None)
    return req_ctx.push(
        affinity_key=f"hash-of-{caller}-key-{key}", user_id=caller, user_name=caller
    )


def _caller_id(caller: str | None) -> str | None:
    return f"account:{caller}" if caller is not None else None


def _caller_label(caller: str | None) -> str | None:
    return f"{caller} ({caller})" if caller is not None else None


def _key(caller: str) -> str:
    """The opaque identity the breaker files ``caller``'s failures under."""
    key = endpoint_health._caller_key(_caller_id(caller))
    assert key is not None
    return key


def _fail(registry: EndpointHealthRegistry, caller: str | None, status: int = 500) -> None:
    registry.record_failure(
        _LOCAL,
        reason="chat_exception",
        exc=_StatusError(status),
        caller_id=_caller_id(caller),
        caller_label=_caller_label(caller),
    )


def _serve(registry: EndpointHealthRegistry, caller: str | None) -> None:
    registry.record_success(_LOCAL, caller_id=_caller_id(caller))


def _state(registry: EndpointHealthRegistry) -> str:
    return registry.snapshot()[_LOCAL]["circuit_state"]


def _skips(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "caller_repeat_skip_breaker"]


# ---------------------------------------------------------------------------
# The reported outage, through the router
# ---------------------------------------------------------------------------


class _Engine(BaseAdapter):
    """Serves every caller but ``mallory``, whose request it fails with a 500."""

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> dict:
        if req_ctx.get().get("user_id") == "mallory":
            raise _StatusError(500)
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(self, messages: list[dict[str, Any]], **params: Any):
        yield self.format_stream_chunk(model=self.config.id, content="ok")


def _deepseek_router() -> FixedRouter:
    """The reported route: one live local endpoint, three remote ones at weight 0."""

    def adapter(endpoint_id: str, base_url: str) -> _Engine:
        return _Engine(
            ModelConfig(
                id=_MODEL,
                name=_MODEL,
                provider="sglang",
                base_url=base_url,
                endpoint_id=endpoint_id,
                pricing={"prompt": "0", "completion": "0"},
            )
        )

    router = FixedRouter(health_registry=EndpointHealthRegistry())
    router.register_route(
        _MODEL,
        [
            (adapter(_LOCAL, "http://localhost:8003/v1"), 1.0),
            (adapter(f"{_MODEL}:deepseek-api", "https://api.deepseek.example/v1"), 0.0),
            (adapter(f"{_MODEL}:ollama-api", "https://ollama.example/v1"), 0.0),
            (adapter(f"{_MODEL}:staging-api", "https://staging.example/v1"), 0.0),
        ],
    )
    return router


async def _chat(router: FixedRouter, caller: str, key: int = 1) -> dict:
    with _as(caller, key):
        return await router.chat_completion(
            _MODEL,
            _MESSAGES,
            routing_options=RoutingRequestOptions(
                affinity_key=f"hash-of-{caller}-key-{key}",
                caller_id=req_ctx.caller(),
                caller_label=req_ctx.caller_label(),
            ),
        )


async def test_with_the_window_off_one_caller_mutes_the_model_as_reported(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    """``CIRCUIT_CALLER_WINDOW_SECONDS=0`` is the old breaker, and the reported outage."""
    monkeypatch.setenv("CIRCUIT_CALLER_WINDOW_SECONDS", "0")
    router = _deepseek_router()

    with pytest.raises(AllCircuitsOpenError) as refused:
        for _ in range(8):
            await _chat(router, "alice")
            with pytest.raises(_StatusError):
                await _chat(router, "mallory")
    assert str(refused.value) == (
        f"No admissible route for model {_MODEL}: {_LOCAL}=circuit_open, "
        f"{_MODEL}:deepseek-api=weight_0, {_MODEL}:ollama-api=weight_0, "
        f"{_MODEL}:staging-api=weight_0"
    )


# ---------------------------------------------------------------------------
# Accounting
# ---------------------------------------------------------------------------


def test_a_success_stamped_with_the_same_instant_excuses_nothing(
    clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """A tie cannot be told apart from a success just before the failure."""
    registry = EndpointHealthRegistry()

    with caplog.at_level(logging.INFO, logger="routing.routers"):
        for _ in range(3):
            _fail(registry, "mallory")
            _serve(registry, "alice")

    # Each success reset the streak, so read what was skipped instead: nothing.
    assert not _skips(caplog)


def test_an_outage_seen_by_two_callers_opens_the_circuit_at_once(clock: _Clock) -> None:
    """Fewer distinct callers than the threshold still trip on their repeats."""
    registry = EndpointHealthRegistry()
    _serve(registry, "alice")

    clock.now += 1
    _fail(registry, "bob")
    _fail(registry, "carol")
    assert _state(registry) == _CircuitState.CLOSED
    clock.now += 1
    _fail(registry, "bob")

    assert _state(registry) == _CircuitState.OPEN


def test_a_caller_counts_at_most_once_a_window_while_others_are_served(
    clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    registry = EndpointHealthRegistry()

    with caplog.at_level(logging.INFO, logger="routing.routers"):
        for _second in range(180):
            _fail(registry, "mallory")
            clock.now += 0.5
            _serve(registry, "alice")
            clock.now += 0.5

    assert _state(registry) == _CircuitState.CLOSED
    # Counted at 0s, 60s and 120s: the endpoint still hears, once a window,
    # that it is failing someone.
    assert len(_skips(caplog)) == 180 - 3


def test_a_success_from_the_same_caller_is_not_somebody_else(clock: _Clock) -> None:
    """Only other callers being served says the endpoint works."""
    registry = EndpointHealthRegistry()
    _serve(registry, "mallory")

    for _ in range(3):
        clock.now += 1
        _fail(registry, "mallory")

    # None was skipped as a repeat.
    assert registry._circuits[_LOCAL].consecutive_failures == 3


def test_credential_rejections_always_count(clock: _Clock) -> None:
    """A 401 rejects the gateway's own key, so it is never the caller's to own."""
    registry = EndpointHealthRegistry()

    for _ in range(3):
        _serve(registry, "alice")
        _fail(registry, "mallory", status=401)
    for _ in range(2):
        _fail(registry, "mallory", status=401)

    assert _state(registry) == _CircuitState.OPEN


# ---------------------------------------------------------------------------
# A caller alone
# ---------------------------------------------------------------------------


def _refused() -> aiohttp.ClientConnectorError:
    key = ConnectionKey("localhost", 8003, False, True, None, None, None, None)
    return aiohttp.ClientConnectorError(key, ConnectionRefusedError(111, "Connection refused"))


async def test_a_lone_callers_retries_cannot_take_a_quiet_model_from_everyone(
    clock: _Clock,
) -> None:
    """The reported shape with nobody else being served while it happens.

    No success came between mallory's retries, so each one counted, and the
    third used to open the circuit: whoever came next met ``AllCircuitsOpenError``.
    """
    router = _deepseek_router()

    for _ in range(10):
        # The engine's own failure every time, never a refusal at the router.
        with pytest.raises(_StatusError):
            await _chat(router, "mallory")
        clock.now += 5

    assert _state(router.endpoint_health_registry) == _CircuitState.CLOSED
    assert (await _chat(router, "alice"))["choices"][0]["message"]["content"] == "ok"


def test_the_first_failure_from_anyone_else_opens_the_circuit_at_once(clock: _Clock) -> None:
    """An endpoint that fails everyone who tries is down, however few try."""
    registry = EndpointHealthRegistry()
    for _ in range(5):
        clock.now += 1
        _fail(registry, "mallory")

    clock.now += 1
    _fail(registry, "bob")

    assert _state(registry) == _CircuitState.OPEN
    # The page names the whole run, the held failures included.
    assert dict(registry._circuits[_LOCAL]._affected_callers) == {
        "mallory (mallory)": 5,
        "bob (bob)": 1,
    }


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(_refused, id="connection-refused"),
        # A black-holed host, past ``serving.http.connect_bounded``.
        pytest.param(
            lambda: aiohttp.ConnectionTimeoutError("Connection timeout to host"),
            id="connect-timeout",
        ),
        pytest.param(lambda: _StatusError(429), id="rate-limited"),
        pytest.param(lambda: _StatusError(401), id="credential-rejected"),
    ],
)
def test_a_failure_no_request_could_cause_opens_the_circuit_for_a_lone_caller(
    clock: _Clock, error: Callable[[], BaseException]
) -> None:
    """An engine that is down still leaves rotation, whoever is calling."""
    registry = EndpointHealthRegistry()

    for _ in range(3):
        clock.now += 1
        registry.record_failure(
            _LOCAL,
            reason="chat_exception",
            exc=error(),
            caller_id=_caller_id("mallory"),
            caller_label=_caller_label("mallory"),
        )

    assert _state(registry) == _CircuitState.OPEN


# ---------------------------------------------------------------------------
# The half-open probe
# ---------------------------------------------------------------------------


def _elapse_cooldown(registry: EndpointHealthRegistry, clock: _Clock) -> None:
    circuit = registry._circuits[_LOCAL]
    circuit.last_opened -= circuit.cooldown_seconds + 1
    clock.now += circuit.cooldown_seconds + 1


def _probe(registry: EndpointHealthRegistry, caller: str, *, fails: bool) -> None:
    claim = registry.begin_dispatch(_LOCAL)
    assert claim is not None
    if fails:
        registry.record_failure(
            _LOCAL,
            reason="chat_exception",
            exc=_StatusError(500),
            caller_id=_caller_id(caller),
            caller_label=_caller_label(caller),
        )
    else:
        registry.record_success(_LOCAL, caller_id=_caller_id(caller))
    registry.end_dispatch(claim)


def test_the_same_callers_retry_cannot_hold_the_circuit_open(clock: _Clock) -> None:
    """A failed probe reopens the circuit only if it is the endpoint's failure.

    The second half of the report: once open, the circuit admits one probe after
    the cooldown, and a caller retrying in a loop is the likeliest to take it.
    When that caller is one the endpoint had served others around -- mallory,
    failing while alice was served -- its failed probe says nothing about the
    endpoint, and the next caller's probe decides.
    """
    registry = EndpointHealthRegistry()
    _serve(registry, "alice")
    clock.now += 1
    _fail(registry, "mallory")
    clock.now += 1
    _serve(registry, "alice")
    clock.now += 1
    _fail(registry, "bob")
    _fail(registry, "carol")
    _fail(registry, "dave")
    assert _state(registry) == _CircuitState.OPEN

    _elapse_cooldown(registry, clock)
    _probe(registry, "mallory", fails=True)
    assert _state(registry) == _CircuitState.HALF_OPEN

    _probe(registry, "alice", fails=False)
    assert _state(registry) == _CircuitState.CLOSED


def test_a_lone_callers_failed_probe_leaves_the_circuit_half_open(clock: _Clock) -> None:
    """What one caller could not open, it cannot hold open either.

    Bob's failure came before alice was served, so it stood behind mallory's
    failures only while it was inside the window -- long enough to open the
    circuit. By the probe it is older than that, and mallory's failed probe
    stands alone: no reopening, so no new cooldown, and the next probe decides.
    """
    registry = EndpointHealthRegistry()
    _fail(registry, "bob")
    clock.now += 1
    _serve(registry, "alice")
    for _ in range(3):
        clock.now += 1
        _fail(registry, "mallory")
    assert _state(registry) == _CircuitState.OPEN

    clock.now += 60
    _elapse_cooldown(registry, clock)
    _probe(registry, "mallory", fails=True)
    assert _state(registry) == _CircuitState.HALF_OPEN

    _probe(registry, "alice", fails=False)
    assert _state(registry) == _CircuitState.CLOSED


# ---------------------------------------------------------------------------
# Who is one caller
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("others_served", [True, False], ids=["busy", "quiet"])
async def test_an_account_is_one_caller_whichever_of_its_keys_it_uses(
    clock: _Clock, others_served: bool
) -> None:
    router = _deepseek_router()

    for key in range(10):
        with pytest.raises(_StatusError):
            await _chat(router, "mallory", key=key)
        clock.now += 1
        if others_served:
            await _chat(router, "alice")
            clock.now += 1

    assert _state(router.endpoint_health_registry) == _CircuitState.CLOSED
    assert (await _chat(router, "bob"))["choices"][0]["message"]["content"] == "ok"


def test_two_accounts_are_two_callers_even_behind_one_key(clock: _Clock) -> None:
    """The docs assistant sends every user's request with a key of its own."""
    registry = EndpointHealthRegistry()

    for account in ("alice", "bob", "alice"):
        with req_ctx.push(affinity_key="hash-of-the-assistants-key", user_id=account):
            registry.record_failure(
                _LOCAL,
                reason="chat_exception",
                exc=_StatusError(500),
                caller_id=req_ctx.caller(),
                caller_label=req_ctx.caller_label(),
            )

    assert _state(registry) == _CircuitState.OPEN


@pytest.mark.parametrize("user_id", [None, "anonymous"])
def test_callers_without_an_account_are_told_apart_by_address(user_id: str | None) -> None:
    def key(affinity_key: str | None) -> str | None:
        with req_ctx.push(affinity_key=affinity_key, user_id=user_id):
            return endpoint_health._caller_key(req_ctx.caller())

    assert key("ip:192.0.2.1") == key("ip:192.0.2.1")
    assert key("ip:192.0.2.1") != key("ip:192.0.2.2")
    # An address that cannot be told is nobody's in particular.
    assert key(None) is None


# ---------------------------------------------------------------------------
# Configuration, bounds and logs
# ---------------------------------------------------------------------------


def test_charged_callers_are_bounded(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    monkeypatch.setattr(endpoint_health, "_MAX_CHARGED_CALLERS", 4)
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "1000")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0")
    registry = EndpointHealthRegistry()

    for n in range(10):
        _fail(registry, f"caller-{n}")
    assert len(registry._circuits[_LOCAL]._charged_callers) == 4

    clock.now += 61
    _fail(registry, "late")
    # Every earlier entry has aged out of the window.
    assert list(registry._circuits[_LOCAL]._charged_callers) == [_key("late")]
