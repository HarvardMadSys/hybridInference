"""Pricing lookup with caching and asynchronous cost-counter increments.

Replaces two duplicated concerns from the prior monolithic completions.py:

- ``get_pricing_for_provider`` and the four inline pricing-lookup blocks
  scattered across the streaming success / streaming error / non-streaming /
  non-streaming-cost paths. Now a single ``PricingLookup.for_routing`` call
  cached by ``endpoint_id`` (fallback ``(provider, base_url)``).
- The charge of a finished request. Now ``CostTracker.charge``, with a typed
  ``Pricing`` input. Its arithmetic is ``serving.storage.utils.price_tokens``,
  which ``calculate_cost`` prices the log row with too.

The handler keeps a single source of truth for the raw adapter pricing dict
(needed by ``LogStore.log_request`` for the api_logs row) by way of
``PricingLookup.raw_dict_for_routing``: same cache, dict-shaped output.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from serving.accounting import Money, get_accounting_policy
from serving.batch.attempts import _OBSERVER as _BILLING_OBSERVER, observe_billing

_REAL_OBSERVE_BILLING = observe_billing
from serving.pricing import effective_pricing, has_scheduled_pricing
from serving.servers.routers.routing_info import Pricing, RoutingInfo
from serving.spend_ledger import ledger_for
from serving.storage.utils import price_tokens

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Mapping


class PricingLookup:
    """Cache adapter pricing keyed by endpoint_id (fallback: provider+base_url).

    An executed attempt's pricing snapshot takes precedence. Without one,
    the adapter config is looked up on every call, a walk over one route's
    adapters: an admin route edit installs a new adapter at runtime and keeps
    its endpoint_id when the target and URL are unchanged. What is cached is
    the pricing read from one config, kept while that config is the one
    installed.
    """

    def __init__(self, *, router: Any, live_table: Any | None = None) -> None:
        """Construct with the active route executor and optional ``LiveRoutingTable``.

        Args:
            router: The :class:`routing.routers.FixedRouter` whose
                ``.routes`` mapping holds the registered adapters in standalone
                mode.
            live_table: Active :class:`LiveRoutingTable` when serving from
                published bundles; preferred over ``router.routes``.
        """
        self._router = router
        self._live_table = live_table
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
        if key is None:
            return None
        config, token = self._lookup_config_and_token(routing)
        if config is None:
            return None
        scheduled = has_scheduled_pricing(config)
        cached = self._typed_cache.get(key)
        if not scheduled and cached is not None and self._token_matches(cached[0], token):
            return cached[1]

        raw = self._lookup_raw_dict_for(key, config, token, scheduled=scheduled)
        typed = _pricing_from_dict(raw) if raw is not None else None
        if not scheduled:
            self._typed_cache[key] = (token, typed)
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

    @staticmethod
    def _token_matches(cached_token: Any, current_token: Any) -> bool:
        """Compare cache tokens by generation-aware identity."""
        if isinstance(cached_token, tuple) and isinstance(current_token, tuple):
            return cached_token[0] is current_token[0] and cached_token[1:] == current_token[1:]
        return cached_token is current_token

    def _lookup_raw_dict_for(
        self,
        key: tuple[str, str | None],
        config: Any,
        token: Any,
        *,
        scheduled: bool,
    ) -> dict[str, str] | None:
        """Resolve and cache static adapter pricing for an already-located *config*."""
        cached = self._dict_cache.get(key)
        if not scheduled and cached is not None and self._token_matches(cached[0], token):
            return cached[1]

        raw = effective_pricing(config)
        if not scheduled:
            self._dict_cache[key] = (token, raw)
        return raw

    def _lookup_raw_dict(self, routing: RoutingInfo) -> dict[str, str] | None:
        """Resolve the registered adapter dict, with caching."""
        key = self._cache_key(routing)
        if key is None:
            return None
        config, token = self._lookup_config_and_token(routing)
        if config is None:
            return None
        return self._lookup_raw_dict_for(
            key, config, token, scheduled=has_scheduled_pricing(config)
        )

    def _live_bundle_for(self, model_or_alias: str) -> tuple[Any | None, int | None]:
        live_table = self._live_table
        if live_table is None or not (
            live_table.has_published_history or live_table.has_any_bundle()
        ):
            return None, None
        if live_table.is_model_retired(model_or_alias):
            return None, None
        bundle = live_table.resolve(model_or_alias)
        if (
            bundle is None
            or live_table.is_model_retired(bundle.model_id)
            or not getattr(bundle.route, "published", True)
        ):
            return None, None
        return bundle, live_table.model_generation(bundle.model_id)

    def _lookup_config_and_token(self, routing: RoutingInfo) -> tuple[Any | None, Any | None]:
        if self._cache_key(routing) is None:
            return None, None
        config = self._walk_routes_for_pricing_config(routing)
        if config is None:
            return None, None
        bundle, generation = self._live_bundle_for(routing.model)
        if bundle is not None and generation is not None:
            return config, (config, bundle.model_id, generation)
        return config, config

    def _walk_routes_for_pricing_config(self, routing: RoutingInfo) -> Any | None:
        """Walk published endpoints (or ``router.routes`` in standalone mode) for a matching config.

        Mirrors the prior ``get_pricing_for_provider`` heuristic from
        completions.py: match by provider, optionally narrow by base_url,
        and (now) prefer an adapter whose ``endpoint_id`` matches when set.
        """
        configs: list[Any]
        live_table = self._live_table
        if live_table is not None and (
            live_table.has_published_history or live_table.has_any_bundle()
        ):
            bundle, _generation = self._live_bundle_for(routing.model)
            if bundle is None:
                return None
            # Prefer active route adapters, then fall back to any published endpoint metadata.
            seen_ids: set[str | int] = set()
            configs = []
            for adapter, _weight in bundle.route.adapters:
                cfg = getattr(adapter, "config", None)
                if cfg is None:
                    continue
                marker = getattr(cfg, "endpoint_id", None) or id(cfg)
                if marker in seen_ids:
                    continue
                seen_ids.add(marker)
                configs.append(cfg)
            for ep in bundle.endpoints:
                cfg = getattr(ep.adapter, "config", None)
                if cfg is None:
                    continue
                marker = ep.spec.endpoint_id or id(cfg)
                if marker in seen_ids:
                    continue
                seen_ids.add(marker)
                configs.append(cfg)
        else:
            if not self._router or routing.model not in getattr(self._router, "routes", {}):
                return None
            route_config = self._router.routes[routing.model]
            configs = [
                config
                for adapter, _ in route_config.adapters
                if (config := getattr(adapter, "config", None)) is not None
            ]

        # Phase 1: prefer endpoint_id match when present (adapters set this
        # explicitly to disambiguate same-provider, multi-key configs).
        if routing.endpoint_id:
            for config in configs:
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
        for config in configs:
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

    What :func:`serving.spend_ledger.charge` is to the other surfaces.
    ``_compute_cost`` and ``serving.storage.utils.calculate_cost`` price the same
    usage alike, given the typed :class:`Pricing` parsed from the same adapter
    dict: both use ``price_tokens``.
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

        The increment is skipped when the computed cost is non-positive (auth
        failures and 4xx error paths never reach this method, but freebie
        models with zero pricing legitimately produce zero cost).

        ``cache_read_tokens`` / ``cache_write_tokens`` are used only for price
        arithmetic here. Both ``None`` (unreported) and ``0`` (measured miss)
        apply no cache discount; the distinct measurement state is preserved
        on the normalized usage dict that the logging path persists.
        """
        pricing = routing.pricing or self._pricing.for_routing(routing)
        has_observer = (
            _BILLING_OBSERVER.get() is not None or observe_billing is not _REAL_OBSERVE_BILLING
        )
        if pricing is None:
            if has_observer:
                # A batch attempt records this charge as unknown, never as zero.
                observe_billing(
                    cost_usd=None,
                    usage={
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": total_tokens,
                        "cache_read_tokens": cache_read_tokens,
                        "cache_write_tokens": cache_write_tokens,
                        "reasoning_tokens": reasoning_tokens,
                    },
                )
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
        enriched = routing.with_billing(pricing=pricing, charged=cost)
        if has_observer:
            charged_usd = None if cost is None else get_accounting_policy().usd_value(cost)
            # What this request is charged, reported to a batch attempt watching it
            # (serving/batch/attempts.py); nothing outside a batch attempt listens.
            observe_billing(
                cost_usd=charged_usd,
                usage={
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": total_tokens,
                    "cache_read_tokens": cache_read_tokens,
                    "cache_write_tokens": cache_write_tokens,
                    "reasoning_tokens": reasoning_tokens,
                },
            )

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
        """Price the token counts with :func:`serving.storage.utils.price_tokens`.

        ``cache_read_tokens`` / ``cache_write_tokens`` may be ``None`` when the
        provider did not report cache usage. This function uses those values
        only for billing arithmetic, where both ``None`` and measured ``0``
        mean that no cache discount applies. The separate logging path carries
        the measurement state into ``api_logs``.
        """
        try:
            return price_tokens(
                prompt_tokens=float(prompt_tokens or 0),
                completion_tokens=float(completion_tokens or 0),
                reasoning_tokens=float(reasoning_tokens or 0),
                total_tokens=float(total_tokens) if total_tokens is not None else None,
                cache_read_tokens=float(cache_read_tokens or 0),
                cache_write_tokens=float(cache_write_tokens or 0),
                prompt_price=pricing.prompt_price,
                completion_price=pricing.completion_price,
                cache_read_price=pricing.cache_read_price,
                cache_write_price=pricing.cache_write_price,
            )
        except (ValueError, TypeError, ArithmeticError):
            return None
