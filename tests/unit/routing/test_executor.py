from __future__ import annotations

import asyncio
import random
from typing import TYPE_CHECKING, Any

import pytest

from routing.routers import (
    AllCircuitsOpenError,
    FixedRouter,
    RouteConfig,
    UnsupportedInputModalityError,
)
from serving.adapters.base import BaseAdapter, ModelConfig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _cfg(mid: str, provider: str = "p") -> ModelConfig:
    return ModelConfig(
        id=mid,
        name=mid,
        provider=provider,
        base_url="http://test",
        context_length=8192,
        max_output_length=4096,
    )


class _StaticWeightResolver:
    def __init__(self, overrides: dict[str, dict[str, float]]) -> None:
        self.overrides = overrides

    def get_snapshot_for_model(self, model_id: str) -> dict[str, float]:
        return self.overrides.get(model_id, {})


class _EchoAdapter(BaseAdapter):
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        text = params.get("content", "ok")
        return self.format_response(content=text, model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:  # pragma: no cover - streaming covered elsewhere
        yield self.format_stream_chunk(model=self.config.id, content="ok")


class _FailAdapter(BaseAdapter):
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        raise RuntimeError("fail")

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        raise RuntimeError("fail")
        yield  # make this an async generator  # pragma: no cover


@pytest.mark.unit
@pytest.mark.asyncio
async def test_failed_request_attaches_routing_provider_to_exception():
    """Regression: a fully-failed non-streaming request must carry the real
    upstream on ``exc._routing`` so the error-log path attributes it to the
    provider instead of the "router" sentinel (which the provider-performance
    aggregations drop)."""
    exe = FixedRouter()
    primary = _FailAdapter(_cfg("m", provider="extension_alias"))
    exe.register_route("m", [(primary, 1.0)])

    with pytest.raises(RuntimeError) as exc_info:
        await exe.chat_completion("m", messages=[{"role": "user", "content": "hi"}])

    routing = getattr(exc_info.value, "_routing", None)
    assert routing is not None
    assert routing["provider"] == "extension_alias"
    assert [a["provider"] for a in routing["failed_attempts"]] == ["extension_alias"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_concurrent_route_selection():
    """Verify concurrent selections do not race or corrupt state."""
    exe = FixedRouter()
    echo = _EchoAdapter(_cfg("m"))
    exe.register_route("m", [(echo, 1.0)])

    async def do_one():
        r = await exe.chat_completion("m", messages=[{"role": "user", "content": "x"}])
        return r["choices"][0]["message"]["content"]

    results = await asyncio.gather(*(do_one() for _ in range(100)))
    assert all(res == "ok" for res in results)


# ---------------------------------------------------------------------------
# admin_only tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# pin_provider tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_runtime_weight_override_zero_excludes_route_and_pin():
    resolver = _StaticWeightResolver({"m": {"b-endpoint": 0.0}})
    exe = FixedRouter(weight_override_resolver=resolver)
    a_cfg = _cfg("m", provider="A")
    a_cfg.endpoint_id = "a-endpoint"
    b_cfg = _cfg("m", provider="B")
    b_cfg.endpoint_id = "b-endpoint"
    a = _EchoAdapter(a_cfg)
    b = _EchoAdapter(b_cfg)
    exe.register_route("m", [(a, 1.0), (b, 1.0)])

    for _ in range(25):
        assert exe._select_adapter("m") is a

    assert exe._select_adapter("m", pin_provider="b-endpoint") is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_pin_keyword_is_refused_instead_of_forwarded_upstream():
    """The pin travels in routing_options; as a keyword it would reach the provider."""
    exe = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="zai"))
    b = _EchoAdapter(_cfg("m", provider="ollama"))
    exe.register_route("m", [(a, 0.8), (b, 0.2)])

    with pytest.raises(TypeError, match="routing_options"):
        await exe.chat_completion(
            "m",
            messages=[{"role": "user", "content": "hi"}],
            pin_provider="ollama",
        )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_emits_routing_chunk_with_provider_and_base_url():
    """Regression: streaming must yield a synthetic _routing chunk first.

    Without this chunk, completions.py falls back to provider="router" and
    pricing=None for streaming requests, because req_ctx.push() inside
    _execute_stream_adapter happens in the background reader task and is
    invisible to the parent coroutine. api_logs would record cost_usd=NULL
    for every streaming request (notably Claude / Anthropic models).
    """
    import json as _json

    exe = FixedRouter()
    primary = _EchoAdapter(_cfg("m", provider="anthropic"))
    primary.config.base_url = "https://api.anthropic.com"
    primary.config.endpoint_id = "m:anthropic-api"
    exe.register_route("m", [(primary, 1.0)])
    exe._select_adapter = lambda model_id, **kw: primary  # type: ignore[assignment]

    chunks: list[Any] = []
    async for chunk in exe.stream_chat_completion(
        "m", messages=[{"role": "user", "content": "hi"}]
    ):
        chunks.append(chunk)

    # First chunk is the synthetic routing metadata.
    assert chunks, "stream produced no chunks"
    first = chunks[0]
    assert isinstance(first, str) and first.startswith("data: ")
    payload = _json.loads(first[len("data: ") :].strip())
    assert payload["choices"] == []
    routing = payload["_routing"]
    assert routing["provider"] == "anthropic"
    assert routing["base_url"] == "https://api.anthropic.com"
    assert routing["endpoint_id"] == "m:anthropic-api"
    assert "fallback" not in routing


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_failed_request_attaches_routing_provider_to_exception():
    """Regression: a fully-failed streaming request must carry the real
    upstream on ``exc._routing`` so the error-log path attributes it to the
    provider instead of guessing from the last in-band ``_routing`` SSE
    chunk the consumer saw."""
    exe = FixedRouter()
    primary = _FailAdapter(_cfg("m", provider="extension_alias"))
    exe.register_route("m", [(primary, 1.0)])

    with pytest.raises(RuntimeError) as exc_info:
        async for _ in exe.stream_chat_completion(
            "m", messages=[{"role": "user", "content": "hi"}]
        ):
            pass

    routing = getattr(exc_info.value, "_routing", None)
    assert routing is not None
    assert routing["provider"] == "extension_alias"
    assert [a["provider"] for a in routing["failed_attempts"]] == ["extension_alias"]


@pytest.mark.unit
def test_admin_only_default_false():
    """RouteConfig defaults admin_only to False."""
    cfg = RouteConfig(adapters=[])
    assert cfg.admin_only is False


@pytest.mark.unit
def test_admin_only_propagated():
    """register_route(..., admin_only=True) sets the flag on route and aliases."""
    exe = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A"))
    exe.register_route("m", [(a, 1.0)], aliases=["m-alias"], admin_only=True)

    assert exe.routes["m"].admin_only is True
    assert exe.routes["m-alias"].admin_only is True
    # Shared reference
    assert exe.routes["m"] is exe.routes["m-alias"]


@pytest.mark.unit
def test_weights_renormalized_when_circuit_breaker_excludes_adapter():
    """Regression: filtered adapters must not distort remaining weight distribution.

    When a circuit breaker excludes an adapter from the pool, the remaining
    weights must be renormalized so that ``random.random()`` (uniform [0,1))
    maps proportionally to the surviving adapters.  Without renormalization,
    the last adapter in the pool absorbed all overflow probability mass,
    getting disproportionately more traffic than its weight warranted.
    """
    exe = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A"))
    b = _EchoAdapter(_cfg("m", provider="B"))
    c = _EchoAdapter(_cfg("m", provider="C"))
    exe.register_route("m", [(a, 1.0), (b, 1.0), (c, 1.0)])

    for _ in range(3):
        exe._on_failure("B", reason="test_failure")
    status = exe.get_provider_status()
    assert status["B"]["circuit_state"] == "open"

    random.seed(42)
    n = 10000
    picks = {"A": 0, "C": 0}
    for _ in range(n):
        chosen = exe._select_adapter("m")
        assert chosen is not None
        assert chosen.config.provider != "B"
        picks[chosen.config.provider] += 1

    frac_a = picks["A"] / n
    frac_c = picks["C"] / n
    assert 0.47 <= frac_a <= 0.53, f"A fraction {frac_a} outside tolerance"
    assert 0.47 <= frac_c <= 0.53, f"C fraction {frac_c} outside tolerance"


@pytest.mark.unit
def test_select_skips_zero_weight_when_positive_circuits_open():
    """Regression: weight=0 (disabled) adapters must never be selected even when
    every positive-weight adapter has its circuit open.

    Pre-fix the cumulative-weight loop's terminal ``return pool[-1][0]``
    fallback could land on a weight=0 adapter when all positive-weight
    adapters were filtered out by the circuit breaker. AllCircuitsOpenError
    is the correct outcome instead: the API layer turns it into a 503 Service
    Unavailable rather than a generic 500.
    """
    from routing.routers import AllCircuitsOpenError

    exe = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A"))
    disabled = _EchoAdapter(_cfg("m", provider="DISABLED"))
    exe.register_route("m", [(a, 1.0), (disabled, 0.0)])

    for _ in range(3):
        exe._on_failure("A", reason="test_failure")

    with pytest.raises(AllCircuitsOpenError):
        exe._select_adapter("m")


@pytest.mark.unit
def test_eligible_adapters_is_empty_for_unknown_or_unpublished_routes():
    """No route, or a staged one, offers nothing to dispatch to."""
    exe = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A"))
    exe.register_route("m", [(a, 1.0)], published=False)

    assert exe.eligible_adapters("m") == []
    assert exe.eligible_adapters("unknown") == []


def _mcfg(provider: str, modalities: list[str]) -> ModelConfig:
    return ModelConfig(
        id="m",
        name="m",
        provider=provider,
        base_url=f"http://{provider}",
        input_modalities=modalities,
    )


@pytest.mark.unit
def test_select_adapter_raises_when_no_route_supports_modality():
    exe = FixedRouter()
    exe.register_route("m", [(_EchoAdapter(_mcfg("A", ["text"])), 1.0)])
    with pytest.raises(UnsupportedInputModalityError) as raised:
        exe._select_adapter("m", required_modalities=frozenset({"image"}))
    assert (raised.value.model_id, raised.value.modalities) == ("m", frozenset({"image"}))
    # A scoped selection keeps the refusal its caller falls through on.
    with pytest.raises(AllCircuitsOpenError):
        exe._select_adapter(
            "m", required_modalities=frozenset({"image"}), endpoint_scope=frozenset({"A"})
        )
