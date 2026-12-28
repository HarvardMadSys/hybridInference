"""Typed routing context that flows through the completions request lifecycle.

Replaces the prior untyped ``routing_info: dict[str, Any]`` that carried
magic keys (``endpoint_id``, ``base_url``, ``provider``, ``pricing``,
``strategy_metadata``, ``upstream_cost_usd``) between layers of the chat-completions
handler.

RouteWise reports its decision under a top-level ``routewise`` key of the
adapter's ``_routing`` block; :func:`merge_adapter_routing` files it under
``strategy_metadata["routewise"]``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from routing.routers import (
    AllCircuitsOpenError,
    TargetUnavailableError,
    UnsupportedInputModalityError,
)
from serving.adapters.key_pool import KeyPoolEmpty, KeyPoolExhausted
from serving.adapters.upstream_limiter import EngineDeclined
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from serving.accounting import Money


def merge_strategy_metadata(
    base: dict[str, Any] | None,
    incoming: dict[str, Any],
) -> dict[str, Any]:
    """Shallow-merge strategy metadata, preserving nested routewise keys."""
    merged = dict(base) if isinstance(base, dict) else {}
    existing_routewise = merged.get("routewise")
    incoming_routewise = incoming.get("routewise")
    merged.update(incoming)
    if isinstance(incoming_routewise, dict):
        merged["routewise"] = {
            **(existing_routewise if isinstance(existing_routewise, dict) else {}),
            **incoming_routewise,
        }
    return merged


@dataclass(frozen=True, slots=True)
class Pricing:
    """Per-provider, per-model upstream pricing.

    Field values mirror the float-parsed values of the adapter pricing dict
    keys (``prompt``/``completion``/``input_cache_reads``/
    ``input_cache_writes``). Units match what ``serving.storage.utils.
    calculate_cost`` consumes — i.e., USD per million tokens — so that
    ``CostTracker._compute_cost`` produces byte-for-byte equivalent results
    against the legacy dict-based path.
    """

    prompt_price: float
    completion_price: float
    cache_read_price: float = 0.0
    cache_write_price: float = 0.0


@dataclass(frozen=True, slots=True)
class RoutingInfo:
    """Per-request routing state carried through the handler pipeline.

    ``pricing`` is the typed in-process view used by
    :class:`~serving.servers.routers.completions_cost.CostTracker`. The
    adapter's raw pricing dict (string-valued, with keys ``prompt`` /
    ``completion`` / ``input_cache_reads`` / ``input_cache_writes``)
    flows through unchanged into ``extra["pricing"]`` so downstream
    components — notably ``LogStore.log_request`` which consumes the dict
    directly — keep working byte-for-byte.

    ``charged`` is what :meth:`CostTracker.charge
    <serving.servers.routers.completions_cost.CostTracker.charge>` computed for
    the request, in the ledger currency: None until the request is charged, and
    when its price is unknown. ``upstream_cost_usd`` is not a substitute: before
    the charge, and for an unpriced request, it holds what the upstream reported.
    """

    request_id: str
    model: str
    provider: str | None = None
    endpoint_id: str | None = None
    base_url: str | None = None
    pricing: Pricing | None = None
    strategy_metadata: dict[str, Any] | None = None
    upstream_cost_usd: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    charged: Money | None = None

    def with_billing(
        self,
        *,
        pricing: Pricing | None,
        charged: Money | None,
    ) -> RoutingInfo:
        """Return a copy with *pricing* and *charged* updated without ``dataclasses.replace``."""
        return RoutingInfo(
            request_id=self.request_id,
            model=self.model,
            provider=self.provider,
            endpoint_id=self.endpoint_id,
            base_url=self.base_url,
            pricing=pricing,
            strategy_metadata=self.strategy_metadata,
            upstream_cost_usd=self.upstream_cost_usd,
            extra=self.extra,
            charged=charged,
        )


def build_initial_routing_info(
    request: Any,
    *,
    request_id: str,
    pin_provider: str | None,
) -> RoutingInfo:
    """Construct the pre-routing ``RoutingInfo`` from the chat request.

    The handler later enriches the returned instance via
    :func:`merge_adapter_routing` (which itself uses :func:`dataclasses.replace`)
    once the adapter response has surfaced its ``_routing`` metadata.
    """
    return RoutingInfo(
        request_id=request_id,
        model=getattr(request, "model", ""),
        provider=pin_provider,
    )


def merge_adapter_routing(
    base: RoutingInfo,
    adapter_routing: dict[str, Any] | None,
) -> RoutingInfo:
    """Return a new ``RoutingInfo`` enriched from an adapter ``_routing`` dict.

    The adapter dict is the wire format produced by routers/adapters (see
    ``apps/backend/routing/routers.py`` and ``adapters/*``) and looks like::

        {
            "provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "endpoint_id": "openai-prod",
            "pricing": {"prompt": "0.5", "completion": "1.5"},
            "strategy_metadata": {"custom_strategy": {...}},
            "upstream_cost_usd": 0.012,
            ...
        }

    Unknown keys are stashed under :attr:`RoutingInfo.extra` to preserve
    the existing behavior of merging the dict into request metadata.
    A top-level ``routewise`` dict (RouteWise's decision record) is stored as
    ``strategy_metadata["routewise"]``.

    The result is also published into the request context
    (:func:`publish_served_route`): this is where the serving layer learns who
    served the request.
    """
    if not adapter_routing:
        return base

    # ``pricing`` from adapters is a string-valued dict (e.g., ``{"prompt":
    # "0.5", "completion": "1.5"}``). ``RoutingInfo.pricing`` is now a typed
    # ``Pricing | None``, so we deliberately route the raw pricing dict into
    # ``extra["pricing"]``; ``PricingLookup.for_routing`` reads it from there
    # and does the typed conversion at the lookup boundary. This keeps the
    # log payload (which still wants the raw dict) byte-for-byte stable.
    known: dict[str, Any] = {}
    extra: dict[str, Any] = dict(base.extra)
    strategy_metadata = (
        dict(base.strategy_metadata) if isinstance(base.strategy_metadata, dict) else None
    )
    routewise: dict[str, Any] | None = None
    field_names = {
        "provider",
        "base_url",
        "endpoint_id",
        "upstream_cost_usd",
    }
    for key, value in adapter_routing.items():
        if key in field_names:
            known[key] = value
        elif key == "strategy_metadata" and isinstance(value, dict):
            strategy_metadata = merge_strategy_metadata(strategy_metadata, value)
        elif key == "routewise" and isinstance(value, dict):
            routewise = value
        elif key == "failed_attempts" and isinstance(value, list):
            existing = extra.get(key)
            extra[key] = [*(existing if isinstance(existing, list) else []), *value]
        else:
            extra[key] = value

    if routewise is not None:
        strategy_metadata = merge_strategy_metadata(
            strategy_metadata,
            {"routewise": routewise},
        )

    # When a hedge backup (or late endpoint switch) overrides endpoint_id
    # without embedding its own pricing snapshot, discard any prior endpoint's
    # pricing so PricingLookup resolves the winning endpoint's actual pricing.
    incoming_endpoint_id = known.get("endpoint_id")
    endpoint_switched = (
        incoming_endpoint_id is not None
        and base.endpoint_id is not None
        and incoming_endpoint_id != base.endpoint_id
    )
    if endpoint_switched and "pricing" not in adapter_routing:
        extra.pop("pricing", None)

    import dataclasses as _dc

    replacements: dict[str, Any] = {}
    for fname in field_names:
        if fname in known:
            replacements[fname] = known[fname]
    if endpoint_switched and "pricing" not in adapter_routing and base.pricing is not None:
        replacements["pricing"] = None
    if strategy_metadata != base.strategy_metadata:
        replacements["strategy_metadata"] = strategy_metadata
    if extra != base.extra:
        replacements["extra"] = extra
    merged = _dc.replace(base, **replacements) if replacements else base
    publish_served_route(merged)
    return merged


def publish_served_route(routing: RoutingInfo) -> None:
    """Record the model and the upstream serving this request in the request context.

    ``RequestLogMiddleware`` reads ``model`` and ``provider`` from the request
    context once the response is over, and the alert rules read them off its
    line: ``p95_latency_per_provider`` keys on ``provider``. The routers set
    both only around each attempt (``req_ctx.push``), which has unwound by
    then, and only the error paths published ``provider`` durably
    (``publish_upstream_provider``). So a successful request's line carried
    neither, and the p95 rule judged failures alone: a provider answering
    slowly but successfully never paged.

    Written durably here, where the adapter's ``_routing`` block names the
    upstream, on success as on failure. In the request's own context, so for a
    stream only what is merged while it is primed counts; that includes its
    routing block, which comes first. The ``"router"`` sentinel is never
    published, for the reason ``publish_upstream_provider`` gives.
    """
    values: dict[str, Any] = {}
    if routing.model:
        values["model"] = routing.model
    if routing.provider and routing.provider != req_ctx.ROUTER_PROVIDER_SENTINEL:
        values[req_ctx.PROVIDER] = routing.provider
    if values:
        req_ctx.update(values)


def _status_code_from_exception(exc: BaseException) -> int:
    """Extract an HTTP status code from common upstream exception shapes.

    A refusal of the gateway's own, which carries no status, is answered by
    its class. Any other exception falls back through:

    1. ``exc.status_code`` (OpenAI / Anthropic SDKs)
    2. ``exc.response.status_code`` (httpx, requests)
    3. ``exc.response.status`` (older httpx-style responses)
    4. ``exc.status`` (aiohttp)
    5. ``exc.code`` (some custom exceptions)

    Returns ``500`` when none of the above yield an integer.
    """
    # No enabled route takes the request's media: the request's to change, and
    # never a 503 a client retries.
    if isinstance(exc, UnsupportedInputModalityError):
        return 400

    # Every circuit is open, or an engine's admission process declined and
    # nothing carried the request to the cloud: it reached no engine.
    if isinstance(exc, (AllCircuitsOpenError, TargetUnavailableError, EngineDeclined)):
        return 503

    # A route whose key pool holds no key at all: it has nothing to send, and
    # no wait fixes that, so the route is unavailable until it holds a key
    # again, not rate-limited. Asked before the 429 below, which it subclasses.
    if isinstance(exc, KeyPoolEmpty):
        return 503

    # Key-pool exhaustion raised before anything was sent: a local
    # precondition (every key muted, typically the tail of a provider 429
    # storm, or reserved above the caller's tier), not an internal error.
    # Answer 429 so clients back off — the same mapping the anthropic
    # surface already applies (issue #1440) — instead of filing the burst
    # as 500 outages.
    if isinstance(exc, KeyPoolExhausted):
        return 429

    response = getattr(exc, "response", None)
    for holder, name in (
        (exc, "status_code"),
        (response, "status_code"),
        (response, "status"),
        (exc, "status"),
        (exc, "code"),
    ):
        value = getattr(holder, name, None)
        if isinstance(value, str) and value.isdecimal() and len(value) == 3:
            value = int(value)
        if isinstance(value, int):
            return value

    return 500


def _provider_for_error(exc_routing: Any) -> str:
    """Resolve the provider label to record on an error log row.

    Prefer the real upstream provider preserved on ``exc._routing`` by the
    routing layer (``routers.py`` attaches ``{"provider": ...}`` when an
    adapter call fails). The request-context ``provider`` is set only inside
    the ``req_ctx.push`` scope wrapping the adapter call, and that scope has
    already been reset by the time an exception reaches the error handler — so
    reading it here yields no provider and a genuine upstream failure would be
    misattributed to the ``"router"`` sentinel, then silently dropped by the
    provider-performance aggregations (which exclude ``provider IN
    ('', 'router')``). Fall back to the context only defensively, then to
    ``"router"`` for genuine pre-routing failures where no upstream was ever
    selected (``exc._routing`` absent, or explicitly set to ``"router"``).

    Mirrors the success path, which already prefers ``routing.provider`` over
    the context (see ``completions.py``).
    """
    if isinstance(exc_routing, dict):
        provider = exc_routing.get("provider")
        if provider:
            return provider
    ctx = req_ctx.get()
    sentinel = req_ctx.ROUTER_PROVIDER_SENTINEL
    return ctx.get(req_ctx.PROVIDER, sentinel) if ctx else sentinel


def _publish_error_provider(exc_routing: Any) -> str:
    """Resolve the error-path provider label and publish it into the context.

    Returns whatever ``_provider_for_error`` resolved, and additionally writes it
    back into ``req_ctx`` when a real upstream was selected. The DB error log
    reads the label from a dict it is handed, but ``RequestLogMiddleware`` and the
    in-process alert rules can only read the request context — and the
    ``req_ctx.push`` scope wrapping the adapter call is already unwound by the
    time an exception reaches the error handler. Without this the request-log
    record carries no provider at all, so an upstream failure is
    indistinguishable from one the gateway raised itself: that is how a relayed
    upstream 401 was filed as a routine auth challenge and logged below the
    default threshold for an hour, and why the failed-request-rate rule could not
    tell the two apart either.

    The ``"router"`` sentinel is deliberately not published: it means no upstream
    was ever selected (a pre-routing failure), so labelling the record with it
    would misattribute the failure *and* defeat the distinction both consumers
    draw — they treat "has a provider" as "an upstream refused us". That rule is
    shared with the other relay paths via ``req_ctx.publish_upstream_provider``;
    this wrapper only adds the routing-specific label resolution.
    """
    provider = _provider_for_error(exc_routing)
    req_ctx.publish_upstream_provider(provider)
    return provider
