"""Tests for routing_info dataclasses."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from serving.servers.routers.routing_info import (
    Pricing,
    RoutingInfo,
    _publish_error_provider,
    _status_code_from_exception,
    merge_adapter_routing,
)
from serving.utils import context as req_ctx


def test_pricing_frozen():
    p = Pricing(prompt_price=0.5, completion_price=1.5)
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.prompt_price = 0.0  # type: ignore[misc]


def test_routing_info_replace_returns_new_instance():
    r = RoutingInfo(request_id="abc", model="gpt-4")
    r2 = dataclasses.replace(r, provider="openai", endpoint_id="openai-prod")
    assert r2.provider == "openai"
    assert r2.endpoint_id == "openai-prod"
    # Original unchanged
    assert r.provider is None
    assert r.endpoint_id is None


def test_routing_info_frozen():
    r = RoutingInfo(request_id="abc", model="gpt-4")
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.provider = "openai"  # type: ignore[misc]


def test_merge_adapter_routing_with_none_returns_base():
    base = RoutingInfo(request_id="rid", model="gpt-4")
    assert merge_adapter_routing(base, None) is base
    assert merge_adapter_routing(base, {}) is base


def test_merge_adapter_routing_merges_strategy_metadata():
    base = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        strategy_metadata={"existing": {"kept": True}},
    )
    enriched = merge_adapter_routing(
        base,
        {
            "strategy_metadata": {"custom": {"value": 1}},
            "routewise": {"selected_provider_type": "quota"},
        },
    )

    assert enriched.strategy_metadata == {
        "existing": {"kept": True},
        "custom": {"value": 1},
        "routewise": {"selected_provider_type": "quota"},
    }


def _exception(**attributes: object) -> Exception:
    return type("_E", (Exception,), attributes)()


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        pytest.param(_exception(status_code=502), 502, id="status-code-attr"),
        pytest.param(
            _exception(response=SimpleNamespace(status_code=503)), 503, id="response-status-code"
        ),
        pytest.param(_exception(response=SimpleNamespace(status=504)), 504, id="response-status"),
        pytest.param(_exception(status=429), 429, id="status-attr"),
        pytest.param(_exception(code=418), 418, id="code-attr"),
        pytest.param(RuntimeError("boom"), 500, id="default"),
        # A None or non-int status_code falls through to the other attributes.
        pytest.param(
            _exception(status_code=None, response=SimpleNamespace(status_code=502)),
            502,
            id="none-status-code-falls-through",
        ),
        pytest.param(
            _exception(status_code="bad", status=408), 408, id="non-int-status-code-falls-through"
        ),
        pytest.param(_exception(status_code="502"), 502, id="numeric-string"),
        # A provider's own error number is no HTTP status.
        pytest.param(_exception(code="1113"), 500, id="provider-error-code"),
    ],
)
def test_status_code_from_exception(exc: Exception, status: int):
    assert _status_code_from_exception(exc) == status


@pytest.fixture
def clean_request_context():
    """Isolate the contextvar writes ``_publish_error_provider`` makes.

    ``req_ctx.update`` sets the context var for the rest of the process, so a
    leaked ``provider`` would silently satisfy a later test's assertions.
    """
    req_ctx.set({})
    yield
    req_ctx.set({})


def test_publish_error_provider_writes_upstream_attribution_into_the_context(
    clean_request_context,
):
    """The producer of the label two consumers key off.

    Regression for a production outage: a local proxy answered 401 to every
    request for an hour, the completions error path re-raised it, and both
    ``RequestLogMiddleware`` and ``FailedRequestRateRule`` saw a bare 401 with no
    provider — indistinguishable from the gateway's own auth challenge, which
    both treat as routine. The ``req_ctx.push`` scope around the adapter call is
    unwound by the time the handler catches the exception, so this republish is
    the only thing that puts the upstream's identity back in the context. Both
    consumer-side fixes are no-ops without it.
    """
    ctx_before = dict(req_ctx.get() or {})
    assert "provider" not in ctx_before

    assert _publish_error_provider({"provider": "diffusiongemma"}) == "diffusiongemma"
    assert req_ctx.get()["provider"] == "diffusiongemma"


def test_publish_error_provider_does_not_publish_the_router_sentinel(clean_request_context):
    """A pre-routing failure has no upstream, so it must leave ``provider`` unset.

    Publishing ``"router"`` would defeat the distinction both consumers draw:
    they read "has a provider" as "an upstream refused us", so a gateway-issued
    401 would start being logged at WARNING and counted as a service failure.
    """
    assert _publish_error_provider(None) == "router"
    assert "provider" not in (req_ctx.get() or {})

    assert _publish_error_provider({"provider": "router"}) == "router"
    assert "provider" not in (req_ctx.get() or {})

    # An empty label resolves to the sentinel and is likewise not published.
    assert _publish_error_provider({"provider": ""}) == "router"
    assert "provider" not in (req_ctx.get() or {})
