"""A request that failed over leaves nothing behind once it is over.

A router remembers each failed attempt's error until it knows which one to raise. The
error's traceback holds the router's frame, and the frame holds the prompt: a router that
kept the errors would keep the whole request until a full garbage collection. The
collector is off here because it hides the difference.
"""

from __future__ import annotations

import asyncio
import gc
import time
import weakref
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

from routing.backends import FixedCloudBackend, LocalBackend
from routing.hybrid import HybridRouter
from routing.routers import FixedRouter, drop_tracebacks, release_errors
from routing.routewise.hedging import HedgedAdapter
from routing.strategies import build_router
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.upstream_limiter import EngineDeclined
from tests.fixtures.hybrid_router import _ForceBackend

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterator

    # Built for each call, as an adapter does: a shared one would keep its traceback.
    _Error = Callable[[], Exception]

MODEL = "m"


class _Prompt(list):  # type: ignore[type-arg]
    """A message list a weak reference can follow."""


class _Down(Exception):
    status = 503


class _Refused(_Down):
    status = 400


def _unreachable() -> NoReturn:
    """Fail as an HTTP library can: a frame below keeps the error it raised."""

    def connect() -> NoReturn:
        refused = OSError("connection refused")
        raise refused

    try:
        connect()
    except OSError as exc:
        raise _Down from exc


def _unreachable_unexplained() -> NoReturn:
    """The same, for an error that names no cause: the first one is only its context."""
    try:
        _unreachable()
    except _Down:
        raise _Down from None


def _declined() -> EngineDeclined:
    return EngineDeclined("declined_at_cutoff", ttft_left_ms=1.0, engine_request_id="r")


class _Upstream(BaseAdapter):
    def __init__(
        self, name: str, error: _Error | None = None, wait: float = 0, **config: Any
    ) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider=name,
                endpoint_id=f"{MODEL}:{name}",
                context_length=100_000,
                input_modalities=["text"],
                **{
                    "base_url": f"https://{name}.example/v1",
                    "pricing": {"prompt": "0.000001", "completion": "0.000001"},
                    **config,
                },
            )
        )
        self.error = error
        self.wait = wait

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        if self.wait:
            await asyncio.sleep(self.wait)
        if self.error is not None:
            raise self.error()
        return self.format_response(content="ok", model=MODEL)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[dict[str, Any], None]:
        if self.wait:
            await asyncio.sleep(self.wait)
        if self.error is not None:
            raise self.error()
        yield {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}


def _table(*adapters: _Upstream) -> FixedRouter:
    table = FixedRouter()
    table.register_route(MODEL, [(a, 1.0 if i == 0 else 1e-9) for i, a in enumerate(adapters)])
    return table


async def _fixed(first: _Error, last: _Error | None) -> Any:
    return _table(_Upstream("first", first), _Upstream("second", last))


async def _hybrid(first: _Error, last: _Error | None) -> Any:
    def pool(cls: Any, name: str, error: _Error | None) -> Any:
        return cls(
            _table(_Upstream(name, error)), endpoint_scope={f"{MODEL}:{name}"}, model_scope={MODEL}
        )

    return HybridRouter(
        policy=_ForceBackend("local", fallbacks=("cloud",)),
        local=pool(LocalBackend, "engine", first),
        cloud=pool(FixedCloudBackend, "cloud", last),
    )


async def _routewise(first: _Error, last: _Error | None) -> Any:
    router = build_router("routewise", {})
    # The cheaper route is the first pick.
    cheap = {"prompt": "0.0000001", "completion": "0.0000001"}
    router.attach_route_table(
        _table(_Upstream("first", first, pricing=cheap), _Upstream("second", last)),
        model_scope={MODEL},
    )
    return router


def _hedge(*legs: _Upstream) -> Any:
    """A RouteWise router that plans a hedge: the first route is fast, but not surely enough."""
    hedge = {"latency_hedge_mode": "probability_target", "latency_slo_sec": 0.2}
    router = build_router("routewise", {**hedge, "random_seed": 3})
    router.attach_route_table(_table(*legs), model_scope={MODEL})
    now = time.time()
    for leg, ttft_ms in zip(legs, (20.0, 50.0, 80.0), strict=False):
        for _ in range(100):
            router._latency_profiles[leg.config.endpoint_id].record(now, ttft_ms)
    return router


async def _hedged(first: _Error, last: _Error | None) -> Any:
    # When both legs of the first hedge fail, the third route gets a hedge of its own.
    return _hedge(_Upstream("first", first), _Upstream("second", last), _Upstream("third", last))


async def _nimbus(first: _Error, last: _Error | None) -> Any:
    engine = _Upstream(
        "engine",
        _declined,
        base_url="http://localhost:18000/v1",
        deployment_type="self_hosted",
        admission="nimbus",
        admission_lease_socket="/run/nimbus.sock",
    )
    router = build_router("nimbus", {"cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1}})
    router.attach_route_table(_table(engine, _Upstream("cloud", last)), model_scope={MODEL})
    return router


@pytest.fixture
def no_collector() -> Iterator[None]:
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


@pytest.fixture
def planned(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The hedges the router planned; a request without one would show nothing here."""
    hedges = []

    class Counted(HedgedAdapter):
        def __init__(self, **kwargs: Any) -> None:
            hedges.append(kwargs["hedge_checkpoints_sec"])
            super().__init__(**kwargs)

    monkeypatch.setattr("routing.routewise.router.HedgedAdapter", Counted)
    return hedges


async def _request(
    router: Any, streaming: bool, *, surface_drops: bool = False
) -> tuple[bool, weakref.ref[_Prompt]]:
    """Send one request; return whether it was served, and what is left of its prompt.

    With *surface_drops* its error ends as at a surface, which drops the tracebacks it logged.
    """
    prompt = _Prompt([{"role": "user", "content": "hi"}])
    served = True
    try:
        if streaming:
            async for _ in router.stream_chat_completion(MODEL, prompt, max_tokens=5):
                pass
        else:
            await router.chat_completion(MODEL, prompt, max_tokens=5)
    except (_Down, asyncio.CancelledError) as exc:
        served = False
        if surface_drops:
            drop_tracebacks([exc])
    # The event loop closes an unfinished async generator a few turns later.
    for _ in range(5):
        await asyncio.sleep(0)
    return served, weakref.ref(prompt)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("last_fails", [False, True], ids=["second_serves", "every_route_fails"])
@pytest.mark.parametrize("streaming", [False, True], ids=["chat", "stream"])
@pytest.mark.parametrize("build", [_fixed, _nimbus, _hybrid, _routewise, _hedged])
async def test_a_failed_over_request_releases_its_prompt(
    no_collector: None, build: Any, streaming: bool, last_fails: bool
) -> None:
    router = await build(_Down, _Down if last_fails else None)

    served, prompt = await _request(router, streaming)

    assert served is not last_fails
    assert prompt() is None


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["chat", "stream"])
@pytest.mark.parametrize(
    ("build", "error"),
    [
        (_fixed, _unreachable),
        (_hybrid, _unreachable),
        (_routewise, _unreachable),
        (_hedged, _unreachable),
        (_fixed, _unreachable_unexplained),
        (_hedged, _unreachable_unexplained),
    ],
)
@pytest.mark.parametrize("last_fails", [False, True], ids=["second_serves", "every_route_fails"])
async def test_an_error_its_own_traceback_keeps_does_not_keep_the_prompt(
    no_collector: None, last_fails: bool, error: _Error, build: Any, streaming: bool
) -> None:
    router = await build(error, error if last_fails else None)

    served, prompt = await _request(router, streaming, surface_drops=True)

    assert served is not last_fails
    assert prompt() is None


@pytest.mark.unit
def test_the_error_that_ends_a_request_keeps_its_traceback_for_the_log() -> None:
    try:
        raise _Down
    except _Down as exc:
        earlier = exc
    try:
        try:
            raise _Down
        except _Down as exc:
            led_to_it = exc
            raise _Down from None
    except _Down as ending:
        release_errors([earlier, led_to_it, ending])

        assert earlier.__traceback__ is None
        assert led_to_it.__traceback__ is not None
        assert ending.__traceback__ is not None


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [False, True], ids=["first_serves", "first_refused"])
@pytest.mark.parametrize("streaming", [False, True], ids=["chat", "stream"])
async def test_a_planned_hedge_that_sent_no_backup_releases_the_prompt(
    no_collector: None, planned: list[Any], streaming: bool, refused: bool
) -> None:
    router = _hedge(_Upstream("first", _Refused if refused else None), _Upstream("second"))

    served, prompt = await _request(router, streaming)

    assert planned
    assert served is not refused
    assert prompt() is None


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["chat", "stream"])
async def test_a_hedge_that_found_no_backup_releases_the_prompt(
    no_collector: None, planned: list[Any], streaming: bool
) -> None:
    # Answers after the last moment a backup could be sent.
    router = _hedge(_Upstream("first", wait=0.2))

    served, prompt = await _request(router, streaming)

    assert planned
    assert served
    assert prompt() is None


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["first", "backup"])
@pytest.mark.parametrize("streaming", [False, True], ids=["chat", "stream"])
async def test_a_hedge_its_caller_left_releases_the_prompt(
    no_collector: None, planned: list[Any], streaming: bool, failing: str
) -> None:
    def leave() -> _Down:
        """The caller leaves in the very turn of the event loop in which the leg fails."""
        request.cancel()
        return _Down()

    legs = (leave, None) if failing == "first" else (_Down, leave)
    router = _hedge(_Upstream("first", legs[0]), _Upstream("second", legs[1]))
    request = asyncio.create_task(_request(router, streaming))

    served, prompt = await request

    assert planned
    assert not served
    assert prompt() is None
