"""Pure construction and delivery of routing feedback observations.

Routing owns which execution attempts produce learning samples, how duplicate
or terminal failures are collapsed, and how strategy metadata reaches
:class:`~routing.routers.RoutingObservation`. Keeping this module free of
direct ``serving`` and HTTP framework imports lets both live serving surfaces
and headless replay harnesses emit identical feedback.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from routing.routers import RoutingObservation

_UNKNOWN_ENDPOINT = "unknown"
_UNSET: Any = object()


class ObservationSink(Protocol):
    """Minimal consumer interface for routing feedback observations."""

    def record_observation(self, obs: RoutingObservation) -> None:
        """Consume one routing observation sample."""


def merge_strategy_metadata(
    base: Mapping[str, Any] | None,
    incoming: Mapping[str, Any],
) -> dict[str, Any]:
    """Shallow-merge strategy metadata, preserving nested ``routewise`` keys."""
    merged = dict(base) if isinstance(base, Mapping) else {}
    existing_routewise = merged.get("routewise")
    incoming_routewise = incoming.get("routewise")
    merged.update(incoming)
    if isinstance(incoming_routewise, Mapping):
        merged["routewise"] = {
            **(dict(existing_routewise) if isinstance(existing_routewise, Mapping) else {}),
            **dict(incoming_routewise),
        }
    return merged


@dataclass(frozen=True, kw_only=True, slots=True)
class FailedAttemptOutcome:
    """Normalized record of one failed routing attempt within a request."""

    endpoint_id: str | None = None
    base_url: str | None = None
    provider: str | None = None
    error_type: str | None = None
    error: str | None = None
    status_code: int | None = None
    uncharged: bool = False

    def resolved_endpoint_id(self) -> str:
        """Resolve observation key using ``endpoint_id > base_url > provider > 'unknown'``."""
        return _resolve_endpoint_key(
            endpoint_id=self.endpoint_id,
            base_url=self.base_url,
            provider=self.provider,
        )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> FailedAttemptOutcome:
        """Normalize a router ``failed_attempts`` mapping into a typed outcome."""
        return cls(
            endpoint_id=_string_or_none(raw.get("endpoint_id")),
            base_url=_string_or_none(raw.get("base_url")),
            provider=_string_or_none(raw.get("provider")),
            error_type=_string_or_none(raw.get("error_type")),
            error=_string_or_none(raw.get("error")),
            status_code=_status_or_none(raw.get("status_code")),
            uncharged=raw.get("uncharged") is True,
        )


@dataclass(frozen=True, kw_only=True, slots=True)
class RoutingExecutionOutcome:
    """Normalized execution outcome of one routed request across its attempts.

    When ``success`` is ``False``, callers must explicitly pass ``status_code``
    (an HTTP status integer or ``None`` when no HTTP status applies) and
    ``uncharged`` (``True`` when no endpoint is charged with the failure).
    Requiring explicit terminal attribution prevents offline replay callers
    from silently defaulting ``KeyPoolExhausted`` (``uncharged=True``) or client
    ``4xx`` (``status_code=400``) failures into penalizable endpoint errors when
    a matching trailing ``failed_attempts`` record is deduplicated.
    """

    model_id: str
    ttft_ms: float | None
    total_latency_ms: float
    prompt_tokens: int
    completion_tokens: int
    success: bool
    request_id: str | None = None
    endpoint_id: str | None = None
    base_url: str | None = None
    provider: str | None = None
    cached_tokens: int | None = None
    strategy_metadata: Mapping[str, Any] = field(default_factory=dict)
    failed_attempts: Sequence[FailedAttemptOutcome] = ()
    status_code: int | None = _UNSET
    uncharged: bool = _UNSET

    def __post_init__(self) -> None:
        """Validate explicit failure attribution on failed outcomes."""
        if not self.success:
            missing: list[str] = []
            if self.status_code is _UNSET:
                missing.append("status_code")
            if self.uncharged is _UNSET:
                missing.append("uncharged")
            if missing:
                fields = ", ".join(missing)
                raise ValueError(
                    "Failed RoutingExecutionOutcome requires explicit terminal "
                    f"failure attribution ({fields})"
                )
            if not isinstance(self.uncharged, bool):
                raise TypeError("Failed RoutingExecutionOutcome 'uncharged' must be a bool")
        else:
            if self.status_code is _UNSET:
                object.__setattr__(self, "status_code", None)
            if self.uncharged is _UNSET:
                object.__setattr__(self, "uncharged", False)

    def resolved_endpoint_id(self) -> str:
        """Resolve terminal observation key using ``endpoint_id > base_url > provider > 'unknown'``."""
        return _resolve_endpoint_key(
            endpoint_id=self.endpoint_id,
            base_url=self.base_url,
            provider=self.provider,
        )


def extract_failed_attempt_outcomes(raw_attempts: Any) -> tuple[FailedAttemptOutcome, ...]:
    """Normalize a raw ``failed_attempts`` sequence into typed outcomes, ignoring non-mappings."""
    if not isinstance(raw_attempts, (list, tuple)):
        return ()
    return tuple(
        FailedAttemptOutcome.from_mapping(item)
        for item in raw_attempts
        if isinstance(item, Mapping)
    )


def outcome_from_routing_metadata(
    *,
    model_id: str,
    routing: Mapping[str, Any] | None,
    request_id: str | None,
    ttft_ms: float | None,
    total_latency_ms: float,
    prompt_tokens: int,
    completion_tokens: int,
    success: bool,
    cached_tokens: int | None = None,
    status_code: int | None = _UNSET,
    uncharged: bool = _UNSET,
) -> RoutingExecutionOutcome:
    """Construct a :class:`RoutingExecutionOutcome` from a router ``_routing`` mapping.

    When ``success`` is ``False``, ``status_code`` and ``uncharged`` must be
    supplied explicitly rather than defaulted or inferred from
    ``failed_attempts``.
    """
    if routing is None:
        return RoutingExecutionOutcome(
            model_id=model_id,
            request_id=request_id,
            ttft_ms=ttft_ms,
            total_latency_ms=total_latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            success=success,
            cached_tokens=cached_tokens,
            status_code=status_code,
            uncharged=uncharged,
        )

    strategy_metadata: dict[str, Any] = {}
    raw_strategy_metadata = routing.get("strategy_metadata")
    if isinstance(raw_strategy_metadata, Mapping):
        strategy_metadata = merge_strategy_metadata(strategy_metadata, raw_strategy_metadata)
    routewise = routing.get("routewise")
    if isinstance(routewise, Mapping):
        strategy_metadata = merge_strategy_metadata(strategy_metadata, {"routewise": routewise})

    return RoutingExecutionOutcome(
        model_id=model_id,
        request_id=request_id,
        endpoint_id=_string_or_none(routing.get("endpoint_id")),
        base_url=_string_or_none(routing.get("base_url")),
        provider=_string_or_none(routing.get("provider")),
        ttft_ms=ttft_ms,
        total_latency_ms=total_latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        success=success,
        cached_tokens=cached_tokens,
        strategy_metadata=strategy_metadata,
        failed_attempts=extract_failed_attempt_outcomes(routing.get("failed_attempts")),
        status_code=status_code,
        uncharged=uncharged,
    )


def build_routing_observations(
    outcome: RoutingExecutionOutcome,
) -> tuple[RoutingObservation, ...]:
    """Build ordered ``RoutingObservation`` learning samples from a normalized outcome.

    Rules:
    - When the request failed and the trailing entry in ``failed_attempts`` resolves
      to the same endpoint key as the terminal failure, drop that trailing entry so
      the final failed dispatch is not counted twice.
    - Deduplicate remaining failed attempts in first-seen order by
      ``(endpoint_key, error_type, error)``.
    - Emit each kept failed attempt as ``terminal=False`` with zero latency, zero
      completion tokens, ``cached_tokens=None``, and
      ``strategy_metadata={"routewise": {"quota_committed": 0.0}}``.
    - Always emit one final ``terminal=True`` observation carrying the terminal
      timings, token counts, authoritative three-state ``cached_tokens``, merged
      ``strategy_metadata``, and failure-only ``status_code`` / ``uncharged``.
    """
    terminal_key = outcome.resolved_endpoint_id()
    failed_attempts = tuple(outcome.failed_attempts)
    if (
        not outcome.success
        and failed_attempts
        and failed_attempts[-1].resolved_endpoint_id() == terminal_key
    ):
        # The router lists the final attempt among the failed ones as well as
        # naming it the terminal endpoint; reporting both would charge two
        # error samples for one dispatch.
        failed_attempts = failed_attempts[:-1]

    observations: list[RoutingObservation] = []
    seen_failed_attempts: set[tuple[str, str | None, str | None]] = set()
    for attempt in failed_attempts:
        failed_key = attempt.resolved_endpoint_id()
        dedupe_key = (
            failed_key,
            _string_or_none(attempt.error_type),
            _string_or_none(attempt.error),
        )
        if dedupe_key in seen_failed_attempts:
            continue
        seen_failed_attempts.add(dedupe_key)
        observations.append(
            RoutingObservation(
                model_id=outcome.model_id,
                endpoint_id=failed_key,
                ttft_ms=None,
                total_latency_ms=0.0,
                token_count=outcome.prompt_tokens,
                prompt_tokens=outcome.prompt_tokens,
                completion_tokens=0,
                success=False,
                request_id=outcome.request_id,
                terminal=False,
                cached_tokens=None,
                strategy_metadata={"routewise": {"quota_committed": 0.0}},
                status_code=_status_or_none(attempt.status_code),
                uncharged=attempt.uncharged is True,
            )
        )

    terminal_strategy_metadata = (
        dict(outcome.strategy_metadata) if isinstance(outcome.strategy_metadata, Mapping) else {}
    )
    observations.append(
        RoutingObservation(
            model_id=outcome.model_id,
            endpoint_id=terminal_key,
            ttft_ms=outcome.ttft_ms,
            total_latency_ms=outcome.total_latency_ms,
            token_count=outcome.prompt_tokens + outcome.completion_tokens,
            prompt_tokens=outcome.prompt_tokens,
            completion_tokens=outcome.completion_tokens,
            success=outcome.success,
            request_id=outcome.request_id,
            terminal=True,
            cached_tokens=outcome.cached_tokens,
            strategy_metadata=terminal_strategy_metadata,
            status_code=None if outcome.success else _status_or_none(outcome.status_code),
            uncharged=not outcome.success and (outcome.uncharged is True),
        )
    )
    return tuple(observations)


def record_routing_feedback(
    router: ObservationSink,
    outcome: RoutingExecutionOutcome,
) -> tuple[RoutingObservation, ...]:
    """Build and forward ``RoutingObservation`` samples to ``router`` in order."""
    observations = build_routing_observations(outcome)
    for observation in observations:
        router.record_observation(observation)
    return observations


def _resolve_endpoint_key(
    *,
    endpoint_id: str | None,
    base_url: str | None,
    provider: str | None,
) -> str:
    return (
        _string_or_none(endpoint_id)
        or _string_or_none(base_url)
        or _string_or_none(provider)
        or _UNKNOWN_ENDPOINT
    )


def _string_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _status_or_none(value: Any) -> int | None:
    """Return a valid HTTP status integer in ``100..599``, or ``None``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 100 <= value <= 599 else None
