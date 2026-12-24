"""A request that failed over leaves nothing behind once it is over.

A router remembers each failed attempt's error until it knows which one to raise. The
error's traceback holds the router's frame, and the frame holds the prompt: a router that
kept the errors would keep the whole request until a full garbage collection. The
collector is off here because it hides the difference.
"""

from __future__ import annotations

import asyncio
import gc
import weakref
from typing import TYPE_CHECKING, Any, NoReturn

import pytest

from routing.backends import FixedCloudBackend, LocalBackend
from routing.hybrid import HybridRouter
from routing.routers import FixedRouter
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
    def __init__(self, name: str, error: _Error | None = None, **config: Any) -> None:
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

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        if self.error is not None:
            raise self.error()
        return self.format_response(content="ok", model=MODEL)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[dict[str, Any], None]:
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


async def _request(router: Any, streaming: bool) -> tuple[bool, weakref.ref[_Prompt]]:
    """Send one request; return whether it was served, and what is left of its prompt."""
    prompt = _Prompt([{"role": "user", "content": "hi"}])
    served = True
    try:
        if streaming:
            async for _ in router.stream_chat_completion(MODEL, prompt, max_tokens=5):
                pass
        else:
            await router.chat_completion(MODEL, prompt, max_tokens=5)
    except _Down:
        served = False
    # The event loop closes an unfinished async generator a few turns later.
    for _ in range(5):
        await asyncio.sleep(0)
    return served, weakref.ref(prompt)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("last_fails", [False, True], ids=["second_serves", "every_route_fails"])
@pytest.mark.parametrize("streaming", [False, True], ids=["chat", "stream"])
@pytest.mark.parametrize("build", [_fixed, _nimbus, _hybrid, _routewise])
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
@pytest.mark.parametrize("build", [_fixed, _hybrid, _routewise])
@pytest.mark.parametrize("error", [_unreachable, _unreachable_unexplained])
async def test_an_error_its_own_traceback_keeps_does_not_keep_the_prompt(
    no_collector: None, error: _Error, build: Any, streaming: bool
) -> None:
    router = await build(error, None)

    served, prompt = await _request(router, streaming)

    assert served
    assert prompt() is None
