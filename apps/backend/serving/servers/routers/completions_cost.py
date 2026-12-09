"""Pricing lookup with caching and asynchronous cost-counter increments.

Replaces two duplicated concerns from the prior monolithic completions.py:

- ``get_pricing_for_provider`` and the four inline pricing-lookup blocks
  scattered across the streaming success / streaming error / non-streaming /
  non-streaming-cost paths. Now a single ``PricingLookup.for_routing`` call
  cached by ``endpoint_id`` (fallback ``(provider, base_url)``).
- ``_schedule_cost_increment`` — moved into ``CostTracker.schedule_increment``
  with a typed ``Pricing`` input and byte-for-byte cost-math parity vs.
  ``serving.storage.utils.calculate_cost`` (covered by an explicit
  parametric equivalence test).

The handler keeps a single source of truth for the raw adapter pricing dict
(needed by ``LogStore.log_request`` for the api_logs row) by way of
``PricingLookup.raw_dict_for_routing``: same cache, dict-shaped output.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from serving.accounting import Money, get_accounting_policy
from serving.batch.attempts import observe_billing
from serving.pricing import effective_pricing, has_scheduled_pricing
from serving.servers.routers.routing_info import Pricing, RoutingInfo
from serving.spend_ledger import ledger_for
from serving.storage.utils import billable_output_tokens
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Mapping

logger = get_logger(__name__)


class PricingLookup:
    """Cache adapter pricing keyed by endpoint_id (fallback: provider+base_url).

    An executed attempt's pricing snapshot takes precedence. Without one,
    the adapter config is looked up on every call, a walk over one route's
    adapters: an admin route edit installs a new adapter at runtime and keeps
    its endpoint_id when the target and URL are unchanged. What is cached is
    the pricing read from one config, kept while that config is the one
    installed.
    """

    def __init__(self, *, router: Any) -> None:
        """Construct with the active route executor.

        Args:
            router: The :class:`routing.routers.FixedRouter` whose
                ``.routes`` mapping holds the registered adapters. The
                lookup walks ``router.routes[model].adapters`` to find the
                config that matches the routing target.
        """
        self._router = router
        # Each value is (the config it was read from, the pricing).
        self._dict_cache: dict[tuple[str, str | None], tuple[Any, dict[str, str] | None]] = {}
        self._typed_cache: dict[tuple[str, str | None], tuple[Any, Pricing | None]] = {}

    # -- public API ----------------------------------------------------------

    def for_routing(self, routing: RoutingInfo) -> Pricing | None:
        """Return the typed :class:`Pricing` for *routing*, or ``None``.

        Resolution order:

        1. Executed-attempt dict in ``routing.extra["pricing"]`` (some
           adapters override their registered pricing per-call; routers
           fill in the executed adapter's price otherwise).
        2. Registry walk by ``routing.endpoint_id`` / ``(provider, base_url)``
           — typed result is cached so float parsing only happens once.
        """
        embedded = self._embedded_pricing_dict(routing)
        if embedded is not None:
            return _pricing_from_dict(embedded)

        key = self._cache_key(routing)
        config = self._lookup_config(routing)
        if key is None or config is None:
            return None
        scheduled = has_scheduled_pricing(config)
        cached = self._typed_cache.get(key)
        if not scheduled and cached is not None and cached[0] is config:
            return cached[1]

        raw = self._lookup_raw_dict(routing)
        typed = _pricing_from_dict(raw) if raw is not None else None
        if not scheduled:
            self._typed_cache[key] = (config, typed)
        return typed

    def raw_dict_for_routing(self, routing: RoutingInfo) -> dict[str, str] | None:
        """Return the raw adapter pricing dict for the api_logs payload.

        ``LogStore.log_request`` consumes the dict directly via
        ``calculate_cost``; preserving the dict shape keeps the api_logs
        ``cost_usd`` column byte-for-byte stable across this refactor.
        """
        embedded = self._embedded_pricing_dict(routing)
        if embedded is not None:
            return embedded
        return self._lookup_raw_dict(routing)

    # -- internals -----------------------------------------------------------

    @staticmethod
    def _embedded_pricing_dict(routing: RoutingInfo) -> dict[str, str] | None:
        """Pull the executed attempt's pricing dict from ``routing.extra``."""
        embedded = routing.extra.get("pricing")
        # An empty snapshot means this attempt was unpriced. Do not borrow a
        # replacement route's price (or a preceding fallback attempt's price).
        if isinstance(embedded, dict):
            return embedded  # type: ignore[return-value]
        return None

    @staticmethod
    def _cache_key(routing: RoutingInfo) -> tuple[str, str | None] | None:
        """Build a stable cache key. ``None`` means "uncacheable" (no info)."""
        if routing.endpoint_id:
            return ("ep", routing.endpoint_id)
        if routing.provider:
            return ("pb", f"{routing.provider}|{routing.base_url or ''}")
        return None

    def _lookup_raw_dict(self, routing: RoutingInfo) -> dict[str, str] | None:
        """Resolve the registered adapter dict, with caching."""
        key = self._cache_key(routing)
        if key is None:
            return None
        config = self._lookup_config(routing)
        if config is None:
            return None
        scheduled = has_scheduled_pricing(config)
        cached = self._dict_cache.get(key)
        if not scheduled and cached is not None and cached[0] is config:
            return cached[1]

        raw = effective_pricing(config)
        if not scheduled:
            self._dict_cache[key] = (config, raw)
        return raw

    def _lookup_config(self, routing: RoutingInfo) -> Any | None:
        if self._cache_key(routing) is None:
            return None
        return self._walk_routes_for_pricing_config(routing)

    def _walk_routes_for_pricing_config(self, routing: RoutingInfo) -> Any | None:
        """Walk ``router.routes[model].adapters`` to find a matching config.

        Mirrors the prior ``get_pricing_for_provider`` heuristic from
        completions.py: match by provider, optionally narrow by base_url,
        and (now) prefer an adapter whose ``endpoint_id`` matches when set.
        """
        if not self._router or routing.model not in getattr(self._router, "routes", {}):
            return None
        route_config = self._router.routes[routing.model]

        # Phase 1: prefer endpoint_id match when present (adapters set this
        # explicitly to disambiguate same-provider, multi-key configs).
        if routing.endpoint_id:
            for adapter, _ in route_config.adapters:
                config = getattr(adapter, "config", None)
                if config is None:
                    continue
                if getattr(config, "endpoint_id", None) == routing.endpoint_id:
                    pricing = getattr(config, "pricing", None)
                    if has_scheduled_pricing(config) or (isinstance(pricing, dict) and pricing):
                        return config
                    return None

        # Phase 2: fall back to provider (+ optional base_url narrowing).
        provider = routing.provider
        base_url = routing.base_url
        if not provider:
            return None
        for adapter, _ in route_config.adapters:
            config = getattr(adapter, "config", None)
            if config is None:
                continue
            if getattr(config, "provider", None) != provider:
                continue
            if base_url and getattr(config, "base_url", None) and config.base_url != base_url:
                continue
            pricing = getattr(config, "pricing", None)
            if has_scheduled_pricing(config) or (isinstance(pricing, dict) and pricing):
                return config
            return None
        return None


def charge_kwargs(usage: Mapping[str, Any]) -> dict[str, Any]:
    """Return the token counts :meth:`CostTracker.charge` takes, read from a normalized *usage*.

    A missing count is 0, and a missing total None ("not reported"), which
    billing reads as evidence of whether the completion count includes
    reasoning (``serving.storage.utils.billable_output_tokens``).
    """
    total = usage.get("total_tokens")
    return {
        "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
        "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
        "total_tokens": int(total) if total is not None else None,
        "cache_read_tokens": usage.get("cache_read_tokens"),
        "cache_write_tokens": usage.get("cache_write_tokens"),
        "reasoning_tokens": int(usage.get("reasoning_tokens", 0) or 0),
    }


def _pricing_from_dict(raw: dict[str, Any]) -> Pricing | None:
    """Convert an adapter pricing dict to typed :class:`Pricing`.

    Returns ``None`` when both ``prompt`` and ``completion`` are absent, or
    when any value fails to parse as a float. A dict with only one of the two
    keys present is accepted (the missing key defaults to 0).
    """
    # In the ledger's arithmetic: floats on USD as always, exact decimals of
    # the configured strings on a native ledger.
    number = get_accounting_policy().number
    try:
        prompt = number(raw.get("prompt", "0"))
        completion = number(raw.get("completion", "0"))
        cache_read = number(raw.get("input_cache_reads", "0") or 0)
        cache_write = number(raw.get("input_cache_writes", "0") or 0)
    except (TypeError, ValueError, ArithmeticError):
        return None
    if "prompt" not in raw and "completion" not in raw:
        return None
    return Pricing(
        prompt_price=prompt,
        completion_price=completion,
        cache_read_price=cache_read,
        cache_write_price=cache_write,
    )


class CostTracker:
    """Compute upstream cost from token usage and record it in the spend ledger.

    Replaces the module-level ``_schedule_cost_increment`` helper from
    completions.py. The cost-math is centralized in ``_compute_cost`` and
    is byte-for-byte equivalent to ``serving.storage.utils.calculate_cost``
    given the same usage and the typed :class:`Pricing` parsed from the
    same adapter dict.
    """

    def __init__(self, *, op_store: Any, pricing: PricingLookup) -> None:
        """Construct with the operational store and pricing lookup.

        Args:
            op_store: The operational store whose counters the costs are
                written to (:func:`serving.spend_ledger.ledger_for`).
                ``None``-tolerant: if there's no operational store
                configured the increment is skipped silently.
            pricing: The shared :class:`PricingLookup` instance. Used
                only as a fallback when ``routing.pricing`` is ``None``.
        """
        self._op_store = op_store
        self._pricing = pricing
        self._background_tasks: set[asyncio.Task[Any]] = set()

    async def schedule_increment(
        self,
        *,
        user_id: str,
        routing: RoutingInfo,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int | None = None,
        cache_read_tokens: int | None = 0,
        cache_write_tokens: int | None = 0,
        reasoning_tokens: int = 0,
        api_key_id: int | None = None,
    ) -> RoutingInfo:
        """Compute cost, schedule the DB increment, return enriched routing.

        The awaitable form of :meth:`charge`, which does the work: nothing here
        suspends.
        """
        return self.charge(
            user_id=user_id,
            routing=routing,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_tokens=reasoning_tokens,
            api_key_id=api_key_id,
        )

    def charge(
        self,
        *,
        user_id: str,
        routing: RoutingInfo,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int | None = None,
        cache_read_tokens: int | None = 0,
        cache_write_tokens: int | None = 0,
        reasoning_tokens: int = 0,
        api_key_id: int | None = None,
    ) -> RoutingInfo:
        """Compute cost, schedule the DB increment, return enriched routing.

        Synchronous, so a caller that must not suspend -- a stream being torn
        down by a cancellation -- can still bill.

        ``api_key_id`` is the key the request was made with (the log row's
        ``metadata["api_key_id"]``), whose own counter is bumped as well.

        Returns a *new* :class:`RoutingInfo` (frozen dataclass) with
        ``pricing`` and ``charged`` populated when pricing is available,
        preserving ``upstream_cost_usd`` as reported by the upstream adapter;
        the cost is recorded in the spend ledger, which counts it against the
        quota at once and writes the counters in the background, so the
        response path is never blocked. If pricing is unavailable, returns
        ``routing`` unchanged.

        The increment is skipped when the computed cost is non-positive
        (matches the prior ``_schedule_cost_increment`` semantics — auth
        failures and 4xx error paths never reach this method, but freebie
        models with zero pricing legitimately produce zero cost).

        ``cache_read_tokens`` / ``cache_write_tokens`` are used only for price
        arithmetic here. Both ``None`` (unreported) and ``0`` (measured miss)
        apply no cache discount; the distinct measurement state is preserved
        on the normalized usage dict that the logging path persists.
        """
        pricing = routing.pricing or self._pricing.for_routing(routing)
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "cache_read_tokens": cache_read_tokens,
            "cache_write_tokens": cache_write_tokens,
            "reasoning_tokens": reasoning_tokens,
        }
        if pricing is None:
            # A batch attempt records this charge as unknown, never as zero.
            observe_billing(cost_usd=None, usage=usage)
            return routing

        cost = self._compute_cost(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            pricing=pricing,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_tokens=reasoning_tokens,
        )

        # Reflect cost back into routing regardless of whether we schedule
        # the increment, so downstream billing surfaces see ``routing.charged``.
        # ``_compute_cost`` is in the ledger currency; the batch observer is a
        # USD contract and receives the USD equivalent of this charge, while
        # ``routing.upstream_cost_usd`` stays untouched as the upstream-reported
        # dollar cost (e.g. OpenRouter ``usage.cost``) or ``None``.
        import dataclasses as _dc

        charged_usd = None if cost is None else get_accounting_policy().usd_value(cost)
        enriched = _dc.replace(routing, pricing=pricing, charged=cost)
        # What this request is charged, reported to a batch attempt watching it
        # (serving/batch/attempts.py); nothing outside a batch attempt listens.
        observe_billing(cost_usd=charged_usd, usage=usage)

        if cost is None or cost <= 0 or self._op_store is None:
            return enriched

        # Recorded in the spend ledger, in the ledger currency, which counts it
        # against the quota at once and writes it to the counters with whatever
        # else is pending.
        task = ledger_for(self._op_store).record(user_id, cost, api_key_id=api_key_id)
        if task is not None:
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        return enriched

    def quote(self, *, routing: RoutingInfo, usage: Mapping[str, Any]) -> Money | None:
        """Return what :meth:`charge` would compute for *usage* on *routing*, recording nothing.

        For a stream, whose usage chunk reaches the client before the stream
        is charged at its end: the chunk states this, and the charge, made from
        the same usage on the same routing, is the same amount. *usage* is a
        normalized usage block, read as the callers of :meth:`charge` read it
        (:func:`charge_kwargs`). None when the price is unknown, as
        :meth:`charge` leaves ``RoutingInfo.charged`` then.
        """
        pricing = routing.pricing or self._pricing.for_routing(routing)
        if pricing is None:
            return None
        try:
            counts = charge_kwargs(usage)
        except (TypeError, ValueError):
            return None
        return self._compute_cost(pricing=pricing, **counts)

    @staticmethod
    def _compute_cost(
        *,
        prompt_tokens: int,
        completion_tokens: int,
        pricing: Pricing,
        total_tokens: int | None = None,
        cache_read_tokens: int | None = 0,
        cache_write_tokens: int | None = 0,
        reasoning_tokens: int = 0,
    ) -> Money | None:
        """Mirror :func:`serving.storage.utils.calculate_cost` byte-for-byte.

        Cache-read / cache-write tokens are subtracted from the billable
        prompt total only when the adapter configures a non-zero cache
        rate (otherwise they fall through to the regular prompt rate, the
        same behavior as the dict-based path).

        ``cache_read_tokens`` / ``cache_write_tokens`` may be ``None`` when the
        provider did not report cache usage. This function uses those values
        only for billing arithmetic, where both ``None`` and measured ``0``
        mean that no cache discount applies. The separate logging path carries
        the measurement state into ``api_logs``.
        """
        try:
            prompt = float(prompt_tokens or 0)
            completion = float(completion_tokens or 0)
            reasoning = float(reasoning_tokens or 0)
            total = float(total_tokens) if total_tokens is not None else None
            cache_r = float(cache_read_tokens or 0)
            cache_w = float(cache_write_tokens or 0)

            number = get_accounting_policy().number
            prompt_p = number(pricing.prompt_price)
            completion_p = number(pricing.completion_price)
            cache_r_p = number(pricing.cache_read_price)
            cache_w_p = number(pricing.cache_write_price)

            billable_prompt = prompt
            if cache_r_p > 0:
                billable_prompt -= cache_r
            if cache_w_p > 0:
                billable_prompt -= cache_w
            billable_prompt = max(billable_prompt, 0.0)

            output = billable_output_tokens(
                prompt_tokens=prompt,
                completion_tokens=completion,
                reasoning_tokens=reasoning,
                total_tokens=total,
            )

            return (
                (number(billable_prompt) * prompt_p / 1_000_000)
                + (number(output) * completion_p / 1_000_000)
                + (number(cache_r) * cache_r_p / 1_000_000)
                + (number(cache_w) * cache_w_p / 1_000_000)
            )
        except (ValueError, TypeError, ArithmeticError):
            return None
