"""Auto mode on the inference surfaces: serving ``auto-*`` with a model chosen per request.

``routing.model_selection`` decides which candidate serves a request. Everything
around that decision that depends on the gateway is here:

- building auto mode from the ``auto:`` section of the model catalog and
  holding the session store (:func:`auto_mode_from_document`, :class:`AutoMode`);
- the runtime switch, ``auto_mode_enabled``, off by default
  (:func:`auto_mode_for`);
- the catalog: the candidates this caller may use, as the route table declares
  them, and whether any endpoint is admitted for each;
- describing a request in protocol-neutral terms (:func:`openai_features`,
  :func:`anthropic_features`) and keying its session (:func:`session_key`);
- rewriting the request for the chosen model (:func:`apply_to_chat_request`,
  :func:`apply_to_anthropic_body`, :func:`strip_foreign_thinking`);
- keeping the chosen model from the caller (:func:`hide_served_model`,
  :class:`AnthropicStreamModelRenamer`).

Once the request names the chosen model it is served exactly as if the caller
had named that model. Its access is checked again, its own router picks the
endpoint, and the request is logged and billed under the model that served it,
with the decision in ``metadata.auto``.

The caller is not told which model that is. Responses name the auto model the
caller asked for, error messages do too, and the console's request history
shows the auto model. Operators see the served model in the log and the admin
views.

Behaviour: ``docs/operator/routing.md`` (Auto models).
"""

from __future__ import annotations

import inspect
import json
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from routing.endpoints import endpoint_id_for_adapter, is_lab_route
from routing.model_selection import (
    AUTO_MODEL_ID,
    AUTO_MODEL_PREFIX,
    AutoConfig,
    AutoConfigError,
    Candidate,
    CandidateInfo,
    Decision,
    DropReason,
    RequestFeatures,
    SessionAction,
    SessionStore,
    TurnKind,
    check_against_catalog,
    drop_reason,
    is_auto_model_id,
    parse_auto_config,
    select,
)
from routing.prefill_load import estimate_prefill_tokens
from serving.adapters.reasoning_effort import declared_public_levels
from serving.exceptions import conceal_served_model
from serving.model_access import (
    model_access_denial,
    model_view_access_denial,
    route_canonical_model_id,
)
from serving.protocols.reasoning import ReasoningIntent
from serving.protocols.text_completions import completion_model, is_completion_model
from serving.routing_runtime.checkout import (
    BoundRequestExecution,
    boot_epoch_role_denied,
    checkout_model,
    resolve_live_routing_table,
)
from serving.routing_runtime.reasoning import ReasoningRefusal, policy_for, unavailable
from serving.routing_runtime.view import resolve_active_live_routing_table
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence

    from serving.adapters.base import ModelConfig
    from serving.routing_runtime.view import (
        PublishedEndpointView,
        PublishedModelView,
        ReadOnlyRoutingSnapshot,
    )
    from serving.utils.session_identity import SessionIdentity

logger = get_logger(__name__)

__all__ = [
    "AUTO_MODE_SETTING_KEY",
    "AnthropicStreamModelRenamer",
    "AutoMode",
    "AutoModelUnavailable",
    "AutoSelection",
    "anthropic_features",
    "apply_to_anthropic_body",
    "apply_to_chat_request",
    "auto_mode_for",
    "auto_mode_from_document",
    "auto_mode_from_readonly_snapshot",
    "candidate_info",
    "hide_served_model",
    "openai_features",
    "served_model_names",
    "session_key",
    "strip_foreign_thinking",
]

#: The runtime setting that turns auto mode on. Off by default: a deployment
#: with an ``auto:`` section serves the auto models only once an admin enables it.
AUTO_MODE_SETTING_KEY = "auto_mode_enabled"


def candidate_info(configs: Sequence[ModelConfig]) -> CandidateInfo:
    """Return what a model can serve whichever of its endpoints ``configs`` describe.

    The least of each limit and the capabilities every endpoint shares, the same
    conservative reading ``/v1/models`` gives a model with several routes: the
    endpoint that ends up serving the request is not known yet.
    """
    efforts = [frozenset(declared_public_levels(cfg)) for cfg in configs]
    return CandidateInfo(
        context_length=min(cfg.context_length for cfg in configs),
        max_output_length=min(cfg.max_output_length for cfg in configs),
        input_modalities=frozenset.intersection(
            *(frozenset(cfg.input_modalities or ["text"]) for cfg in configs)
        ),
        supports_tools=all(cfg.supports_tools for cfg in configs),
        reasoning_efforts=frozenset.intersection(*efforts),
    )


def _route_info(
    route: Any,
    entries: Sequence[tuple[Any, float]],
    *,
    features: RequestFeatures | None = None,
    intent: ReasoningIntent | None = None,
    candidate: Candidate | None = None,
) -> CandidateInfo:
    """Describe eligible endpoints, applying a choice only once it is known."""
    policy = policy_for(route)
    if (
        policy is not None
        and intent is not None
        and features is not None
        and (intent.is_explicit or candidate is not None)
    ):
        resolved = policy.resolve(
            intent, candidate=candidate.reasoning_effort if candidate else None
        )
        if resolved is not None:
            scope = policy.scope(resolved, route, modalities=features.input_modalities - {"text"})
            configs = [a.config for a, _ in entries if endpoint_id_for_adapter(a) in scope]
            if not configs:
                raise unavailable()
            # An explicit choice replaces the tier default even if the
            # default's only endpoint is offline. Check all other constraints.
            return replace(candidate_info(configs), reasoning_efforts=frozenset(policy.endpoints))

    # With no admitted endpoint, still describe the configured model's other
    # limits for refusal reporting. Never use this fallback for dispatch.
    info = candidate_info([adapter.config for adapter, _ in entries or route.adapters])
    if policy is None:
        return info
    available = {endpoint_id_for_adapter(a) for a, _ in entries}
    levels = frozenset(
        level for level in policy.supported_efforts if policy.endpoints[level] & available
    )
    return replace(info, reasoning_efforts=levels)


def _registered_catalog(routes: Mapping[str, Any]) -> dict[str, CandidateInfo]:
    """Every name the route table answers to, canonical or alias, and what it serves."""
    return {
        name: _route_info(route, route.adapters)
        for name, route in routes.items()
        if route.adapters and getattr(route, "published", True)
    }


def _endpoint_configs(endpoints: Sequence[PublishedEndpointView]) -> list[Any]:
    return [ep.config for ep in endpoints]


def _registered_catalog_from_snapshot(
    snapshot: ReadOnlyRoutingSnapshot,
) -> dict[str, CandidateInfo]:
    """Every published chat/completion name in *snapshot*, canonical or alias."""
    catalog: dict[str, CandidateInfo] = {}
    for name, view in snapshot.chat_entries():
        if view.active_endpoints:
            info = candidate_info(_endpoint_configs(view.active_endpoints))
            # Strict selection can bind a level to a subset of the published endpoints.
            if view.reasoning_policy is not None:
                info = replace(
                    info, reasoning_efforts=frozenset(view.reasoning_policy.supported_efforts)
                )
            catalog[name] = info
    return catalog


class AutoModelUnavailable(Exception):
    """No candidate of the tier can serve the request.

    Attributes:
        status_code: 404 when the caller can use none of the tier's models (the
            answer an unknown model gets, so the tier's contents are not
            disclosed), 503 when one could serve but none of its endpoints is
            admitted, 400 when every model the caller can use is unable to serve
            this request.
        detail: The message for a 400 or a 503. A 404 is worded by the surface,
            as its unknown-model answer is.
    """

    def __init__(
        self,
        status_code: int,
        detail: str | None = None,
        *,
        reasoning: ReasoningRefusal | None = None,
    ):
        """Keep the protocol error when an Auto rejection also names a reasoning failure."""
        self.status_code = status_code
        self.detail = detail
        self.reasoning = reasoning
        super().__init__(detail or f"auto model unavailable ({status_code})")


@dataclass(frozen=True)
class _Reachable:
    """A candidate's model as this caller can reach it."""

    canonical: str
    info: CandidateInfo
    #: Whether an endpoint is admitted now (``eligible_adapters``).
    up: bool
    dropped: tuple[tuple[Candidate, DropReason], ...] = ()
    #: The model was up but reasoning controls ruled out every choice before selection.
    early_refusal: bool = False


def _offline_drop_reason(
    route: Any, candidate: Candidate, features: RequestFeatures, intent: ReasoningIntent
) -> DropReason:
    """A known level is retryable only if one configured endpoint could serve it.

    Use the same published level and hard limits as selection. These endpoints
    are for refusal reporting only and must never enter the admitted catalog.
    """
    policy = policy_for(route)
    assert policy is not None
    resolved = policy.resolve(intent, candidate=candidate.reasoning_effort)
    assert resolved is not None
    endpoints = policy.endpoints[resolved.level]
    levels = frozenset(policy.endpoints)
    refusal = DropReason.EFFORT
    for adapter, _ in route.adapters:
        if endpoint_id_for_adapter(adapter) not in endpoints or is_lab_route(adapter):
            continue
        info = replace(candidate_info([adapter.config]), reasoning_efforts=levels)
        reason = drop_reason(candidate, info, features)
        if reason is None:
            return DropReason.UNAVAILABLE
        refusal = reason
    return refusal


def _candidate_entry(
    canonical: str,
    route: Any,
    entries: Sequence[tuple[Any, float]],
    candidates: Sequence[Candidate],
    features: RequestFeatures,
    intent: ReasoningIntent,
) -> _Reachable:
    """Check each level before scoring, sharing only the model's access check.

    The selector's catalog has one slot per model. Pass it a representative
    that cleared the constraints and exclude the other levels that did not.
    No candidate's limits may veto a different level of the same model.
    """
    dropped = []
    accepted = None
    fallback = None
    for candidate in candidates:
        try:
            info = _route_info(
                route, entries, features=features, intent=intent, candidate=candidate
            )
        except ReasoningRefusal as exc:
            reason = (
                _offline_drop_reason(route, candidate, features, intent)
                if exc.status == 503
                else DropReason.EFFORT
            )
            dropped.append((candidate, reason))
            continue
        fallback = info
        reason = drop_reason(candidate, info, features)
        if reason is None:
            accepted = info
        else:
            dropped.append((candidate, reason))
    return _Reachable(
        canonical,
        accepted or fallback or _route_info(route, entries),
        bool(entries) and fallback is not None,
        dropped=tuple(dropped),
        early_refusal=bool(entries) and fallback is None,
    )


@dataclass
class AutoSelection:
    """The model chosen for one request, and how to record the choice.

    Attributes:
        requested: The auto model the caller named.
        decision: What selection decided.
        candidate: The chosen candidate.
        model_id: The chosen model's canonical id; the request is rewritten to it.
        turn: Where the request falls in its session.
        prompt_tokens: The prompt estimate the context check used.
        session_source: ``declared`` when the client named its session,
            ``conversation`` when only the conversation's opening identifies it,
            ``None`` when nothing does and no state was kept.
        switches: How often the session's model has changed, this request
            included. Non-zero means the history may hold another model's output.
        served_names: Every name the chosen model goes by -- its id, aliases,
            display name and upstream model ids -- for keeping it out of what
            the caller is told.
        effort_applied: Whether the candidate's reasoning effort was written into
            the request. The caller's own setting is never overridden.
    """

    requested: str
    decision: Decision
    candidate: Candidate
    model_id: str
    turn: TurnKind
    prompt_tokens: int
    session_source: str | None
    switches: int
    served_names: frozenset[str] = frozenset()
    effort_applied: bool = False

    def log_metadata(self) -> dict[str, Any]:
        """Return the ``metadata.auto`` block for the request log."""
        decision = self.decision
        return {
            "requested": self.requested,
            "profile": decision.profile,
            "profile_version": decision.profile_version,
            "scorer_version": decision.scorer_version,
            "chosen": str(self.candidate),
            "ranked": [str(candidate) for candidate in decision.ranked],
            "dropped": {str(candidate): reason.value for candidate, reason in decision.dropped},
            "session_action": decision.session_action.value,
            "session_source": self.session_source,
            "switches": self.switches,
            "turn": self.turn.value,
            "prompt_tokens_estimate": self.prompt_tokens,
            "effort_applied": self.candidate.reasoning_effort if self.effort_applied else None,
        }


class AutoMode:
    """The loaded ``auto:`` section and the sessions it is keeping."""

    def __init__(self, config: AutoConfig, *, sessions: SessionStore | None = None):
        """Hold ``config``, with a session store sized by its session settings."""
        self.config = config
        self.sessions = sessions or SessionStore(
            idle_timeout_seconds=config.idle_timeout_seconds,
            max_sessions=config.max_sessions,
        )

    async def reachable(
        self,
        requested: str,
        router_exec: Any,
        user_ctx: dict[str, Any] | None,
        visibility_resolver: Any | None,
        *,
        grant_scope: bool = True,
        features: RequestFeatures | None = None,
        intent: ReasoningIntent | None = None,
        app_services: Any | None = None,
        routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
        model_view_lookup: Callable[[str], Any | None] | None = None,
    ) -> dict[str, _Reachable]:
        """Return the tier's models this caller may use, by the names candidates use.

        A model the caller could not use by name -- unregistered, unpublished,
        above its role, disabled by it, outside its grant -- is left out
        (``model_access_denial``), and so is a completion model, which takes no
        chat request. Only queries: admission is read through
        ``eligible_adapters``, which claims nothing.
        """
        profile = self.config.resolve(requested)
        if profile is None:
            return {}
        if (
            (routing_snapshot is not None or model_view_lookup is not None)
            and features is None
            and intent is None
        ):
            reachable_from_snapshot: dict[str, _Reachable] = {}
            for model_id in dict.fromkeys(candidate.model_id for candidate in profile.candidates):
                if routing_snapshot is not None:
                    view = routing_snapshot.resolve_chat_or_completion(model_id)
                else:
                    assert model_view_lookup is not None
                    candidate_view = model_view_lookup(model_id)
                    view = (
                        candidate_view
                        if candidate_view is not None and candidate_view.model_type != "embedding"
                        else None
                    )
                if (
                    view is None
                    or not view.active_endpoints
                    or view.model_type == "completion"
                    or is_completion_model(ep.config for ep in view.active_endpoints)
                ):
                    continue
                denial = await model_view_access_denial(
                    view,
                    user_ctx,
                    visibility_resolver=visibility_resolver,
                    grant_scope=grant_scope,
                )
                if denial is not None:
                    continue
                entries_eps = view.eligible_endpoints or view.active_endpoints
                info = candidate_info(_endpoint_configs(entries_eps))
                if view.reasoning_policy is not None:
                    available = {ep.endpoint_id for ep in entries_eps}
                    levels = frozenset(
                        level
                        for level in view.reasoning_policy.supported_efforts
                        if view.reasoning_policy.endpoints[level] & available
                    )
                    info = replace(info, reasoning_efforts=levels)
                reachable_from_snapshot[model_id] = _Reachable(
                    view.model_id, info, bool(view.eligible_endpoints)
                )
            return reachable_from_snapshot
        active_table = resolve_active_live_routing_table(app_services, router_exec)
        live_table = (
            active_table
            if active_table is not None
            else resolve_live_routing_table(app_services, router_exec)
        )
        reachable: dict[str, _Reachable] = {}
        by_model: dict[str, list[Candidate]] = {}
        for candidate in profile.candidates:
            by_model.setdefault(candidate.model_id, []).append(candidate)
        for model_id, candidates in by_model.items():
            cand_bundle = None
            if active_table is not None:
                if active_table.is_model_retired(model_id):
                    continue
                resolved_bundle = active_table.resolve(model_id)
                if resolved_bundle is None or resolved_bundle.model_type == "embedding":
                    continue
                cand_bundle = resolved_bundle
                route = cand_bundle.route
            else:
                if live_table is not None and live_table.is_model_retired(model_id):
                    continue
                route = router_exec.routes.get(model_id)
            if route is None or not route.adapters or completion_model(route):
                continue
            canonical = (
                cand_bundle.model_id
                if cand_bundle is not None
                else route_canonical_model_id(route, model_id)
            )
            if live_table is not None and live_table.security_gate.is_model_retired(canonical):
                continue
            effective_required_role = (
                live_table.effective_required_role_for_bundle(cand_bundle)
                if live_table is not None and cand_bundle is not None
                else None
            )
            denial = await model_access_denial(
                route,
                model_id,
                user_ctx,
                visibility_resolver=visibility_resolver,
                effective_required_role=effective_required_role,
                grant_scope=grant_scope,
            )
            if denial is not None or boot_epoch_role_denied(
                live_table, cand_bundle, canonical, user_ctx
            ):
                continue
            blocked = (
                live_table is not None
                and live_table.security_gate.transition_block_for(canonical) is not None
            )
            effective_router = cand_bundle.route_table if cand_bundle is not None else router_exec
            eligible = [] if blocked else effective_router.eligible_adapters(canonical)
            if features is not None and policy_for(route) is not None:
                # Even offline, distinguish an unsupported level from a known
                # one with no admitted endpoint. Check only accessible models.
                reachable[model_id] = _candidate_entry(
                    canonical, route, eligible, candidates, features, intent or ReasoningIntent()
                )
            else:
                reachable[model_id] = _Reachable(
                    canonical, _route_info(route, eligible or route.adapters), bool(eligible)
                )
        return reachable

    async def select_with_checkout(
        self,
        requested: str,
        features: RequestFeatures,
        *,
        router_exec: Any,
        user_ctx: dict[str, Any] | None,
        visibility_resolver: Any | None,
        session: tuple[Hashable, str | None] | None,
        app_services: Any | None = None,
        intent: ReasoningIntent | None = None,
        validator: Callable[[BoundRequestExecution, Candidate], Any] | None = None,
    ) -> tuple[AutoSelection, BoundRequestExecution]:
        """Choose a model, lock its ``BoundRequestExecution``, validate it, then commit session state."""
        profile = self.config.resolve(requested)
        if profile is None:
            raise AutoModelUnavailable(404)
        intent = intent or ReasoningIntent()
        key, source = session if session is not None else (None, None)
        excluded: set[Candidate] = set()
        unreachable_models: set[str] = set()
        rechecked_info: dict[str, _Reachable] = {}
        max_attempts = len(profile.candidates) + 1
        last_reachable: dict[str, _Reachable] = {}

        def _filtered_reachable(current: Mapping[str, _Reachable]) -> dict[str, _Reachable]:
            return {
                mid: rechecked_info.get(mid, entry)
                for mid, entry in current.items()
                if mid not in unreachable_models
            }

        for _ in range(max_attempts):
            reachable = await self.reachable(
                requested,
                router_exec,
                user_ctx,
                visibility_resolver,
                app_services=app_services,
                features=features,
                intent=intent,
            )
            last_reachable = reachable
            catalog = {model_id: entry.info for model_id, entry in reachable.items() if entry.up}
            state = self.sessions.get(key) if key is not None else None
            # A failed checkout for one level need not exclude other levels
            # of this model. Keep the original tier version and ordering.
            dropped = {c: why for entry in reachable.values() for c, why in entry.dropped}
            remaining = profile
            if excluded or dropped:
                remaining = replace(
                    profile,
                    candidates=tuple(
                        c for c in profile.candidates if c not in excluded and c not in dropped
                    ),
                )
            decision = select(remaining, features, catalog, state)
            if dropped:
                dropped.update(decision.dropped)
                decision = replace(
                    decision,
                    dropped=tuple((c, dropped[c]) for c in profile.candidates if c in dropped),
                )
            chosen = decision.chosen
            if chosen is None:
                effective_reachable = _filtered_reachable(reachable)
                failure = _unavailable(requested, profile.candidates, effective_reachable, features)
                # Preserve Auto's rejection row (including a wholly offline tier).
                # Only an early reasoning refusal bypasses the surface's Auto logger.
                if isinstance(failure, ReasoningRefusal) and (
                    catalog
                    or not any(entry.early_refusal for entry in effective_reachable.values())
                ):
                    raise AutoModelUnavailable(failure.status, str(failure), reasoning=failure)
                raise failure

            execution = checkout_model(
                chosen.model_id,
                router_exec=router_exec,
                app_services=app_services,
            )
            mark_unreachable = False
            updated_reachable: _Reachable | None = None
            try:
                valid = (
                    execution.route is not None
                    and bool(execution.route.adapters)
                    and not completion_model(execution.route)
                )
                if not valid:
                    mark_unreachable = True
                if valid:
                    denial = await execution.check_access(
                        user_ctx, visibility_resolver=visibility_resolver
                    )
                    if denial is not None:
                        valid = False
                        mark_unreachable = True
                if valid and execution.security_gate is not None:
                    if execution.security_gate.is_model_retired(execution.canonical_model_id):
                        valid = False
                        mark_unreachable = True
                    elif (
                        execution.security_gate.transition_block_for(execution.canonical_model_id)
                        is not None
                    ):
                        valid = False
                if valid:
                    eligible = execution.effective_router_exec.eligible_adapters(
                        execution.canonical_model_id
                    )
                    if not eligible:
                        valid = False
                    else:
                        try:
                            eligible_info = _route_info(
                                execution.route,
                                eligible,
                                features=features,
                                intent=intent,
                                candidate=chosen,
                            )
                        except ReasoningRefusal:
                            # A publication between discovery and checkout changed
                            # the supported levels. Rebuild the catalog before retry.
                            valid = False
                        else:
                            if drop_reason(chosen, eligible_info, features) is not None:
                                valid = False
                                updated_reachable = _Reachable(
                                    canonical=execution.canonical_model_id,
                                    info=eligible_info,
                                    up=False,
                                )
                if valid and validator is not None:
                    verdict = validator(execution, chosen)
                    if inspect.isawaitable(verdict):
                        verdict = await verdict
                    valid = bool(verdict)
            except BaseException:
                execution.release()
                raise

            if not valid:
                execution.release()
                excluded.add(chosen)
                if mark_unreachable:
                    unreachable_models.add(chosen.model_id)
                elif updated_reachable is not None:
                    rechecked_info[chosen.model_id] = updated_reachable
                continue

            try:
                if decision.next_state is not None:
                    switches = decision.next_state.switches
                else:
                    switches = state.switches if state is not None else 0
                assert execution.route is not None
                selection = AutoSelection(
                    requested=requested,
                    decision=decision,
                    candidate=chosen,
                    model_id=execution.canonical_model_id,
                    turn=features.turn,
                    prompt_tokens=features.prompt_tokens,
                    session_source=source if key is not None else None,
                    switches=switches,
                    served_names=served_model_names(
                        [adapter.config for adapter, _ in execution.route.adapters],
                        chosen.model_id,
                    ),
                )
                if key is not None and decision.next_state is not None:
                    self.sessions.put(key, decision.next_state)
            except BaseException:
                execution.release()
                raise
            return selection, execution

        raise _unavailable(
            requested, profile.candidates, _filtered_reachable(last_reachable), features
        )

    async def select(
        self,
        requested: str,
        features: RequestFeatures,
        *,
        router_exec: Any,
        user_ctx: dict[str, Any] | None,
        visibility_resolver: Any | None,
        session: tuple[Hashable, str | None] | None,
        app_services: Any | None = None,
        intent: ReasoningIntent | None = None,
    ) -> AutoSelection:
        """Choose the model for one request to ``requested`` and remember it for the session.

        Args:
            requested: The auto model the caller named; it must name a tier.
            features: The request.
            router_exec: The route table.
            user_ctx: The caller.
            visibility_resolver: Source of runtime visibility overrides.
            intent: Explicit reasoning controls to check before choosing a model.
            session: The session's key and its source, from :func:`session_key`,
                or ``None`` when the request belongs to no session.
            app_services: Optional application services providing ``live_routing_table``.

        Raises:
            AutoModelUnavailable: No candidate can serve the request.
        """
        selection, execution = await self.select_with_checkout(
            requested,
            features,
            router_exec=router_exec,
            user_ctx=user_ctx,
            visibility_resolver=visibility_resolver,
            session=session,
            intent=intent,
            app_services=app_services,
        )
        execution.release()
        return selection


def _unavailable(
    requested: str,
    candidates: Sequence[Candidate],
    reachable: Mapping[str, _Reachable],
    features: RequestFeatures,
) -> AutoModelUnavailable | ReasoningRefusal:
    """Say why nothing could serve, in terms that do not name the tier's models."""
    reasons: list[DropReason] = []
    for candidate in candidates:
        entry = reachable.get(candidate.model_id)
        if entry is None:
            continue
        reason = dict(entry.dropped).get(candidate) or drop_reason(candidate, entry.info, features)
        if reason is None:
            # Able to serve, so it was left out only for having no endpoint admitted.
            return AutoModelUnavailable(
                503, f"No provider is currently available for model '{requested}'"
            )
        reasons.append(reason)
    # An offline effort that meets all limits may recover. Another level failing the tools or
    # context check does not make that refusal permanent.
    if DropReason.UNAVAILABLE in reasons:
        return unavailable()
    for reason in reasons:
        if reason is DropReason.CONTEXT:
            return AutoModelUnavailable(
                400, f"The request is too long for every model '{requested}' can use"
            )
        if reason is DropReason.MODALITY:
            kinds = ", ".join(sorted(features.input_modalities - {"text"})) or "this"
            return AutoModelUnavailable(
                400, f"No model '{requested}' can use accepts {kinds} input"
            )
        if reason is DropReason.TOOLS:
            return AutoModelUnavailable(400, f"No model '{requested}' can use supports tools")
    if DropReason.EFFORT in reasons:
        return ReasoningRefusal(
            "No model in this Auto tier supports the requested reasoning controls"
        )
    return AutoModelUnavailable(404)


async def auto_mode_enabled() -> bool:
    """Return whether the runtime switch is on, reading the registry default if it cannot be read."""
    from serving.config.runtime_settings import (
        RUNTIME_SETTINGS_REGISTRY,
        get_runtime_settings_instance,
    )

    try:
        return await get_runtime_settings_instance().get_bool(AUTO_MODE_SETTING_KEY)
    except Exception:
        return bool(RUNTIME_SETTINGS_REGISTRY[AUTO_MODE_SETTING_KEY]["default"])


async def auto_mode_for(model_id: Any, services: Any) -> AutoMode | None:
    """Return the auto mode that serves ``model_id``, or ``None`` to serve it as named.

    Only a name in the auto namespace that a configured tier answers to reads the
    runtime switch, so a request naming a real model costs one string comparison.
    """
    if not isinstance(model_id, str) or not is_auto_model_id(model_id):
        return None
    auto_mode = getattr(services, "auto_mode", None)
    if auto_mode is None or auto_mode.config.resolve(model_id) is None:
        return None
    if not await auto_mode_enabled():
        return None
    return auto_mode


def _auto_mode_from_catalog(
    data: Any,
    catalog: Mapping[str, CandidateInfo],
    *,
    is_completion: Callable[[str], bool],
) -> AutoMode | None:
    raw = data.get("auto") if isinstance(data, dict) else None
    if raw is None:
        return None
    try:
        config = parse_auto_config(raw)
    except AutoConfigError as exc:
        for problem in exc.problems:
            logger.error(f"Auto mode is off: {problem}")
        return None
    check = check_against_catalog(config, catalog)
    for warning in check.warnings:
        logger.warning(f"Auto mode: {warning}")
    for profile in config.profiles.values():
        for candidate in profile.candidates:
            if is_completion(candidate.model_id):
                # Skipped at every selection (AutoMode.reachable).
                logger.warning(
                    f"Auto mode: auto.profiles.{profile.name}: {candidate}: a completion "
                    "model takes no chat request; skipped"
                )
    if check.conflicts:
        for conflict in check.conflicts:
            logger.error(f"Auto mode is off: {conflict}")
        return None
    logger.info(
        f"Auto mode configured: {sorted(config.virtual_model_ids)}, "
        f"{AUTO_MODEL_ID!r} = {AUTO_MODEL_PREFIX}{config.default_profile}. "
        f"Served while the runtime setting {AUTO_MODE_SETTING_KEY} is on."
    )
    return AutoMode(config)


def auto_mode_from_document(data: Any, routes: Mapping[str, Any]) -> AutoMode | None:
    """Build auto mode from a parsed registry, or ``None`` to leave it off."""

    def _route_is_completion(model_id: str) -> bool:
        route = routes.get(model_id)
        return route is not None and completion_model(route)

    return _auto_mode_from_catalog(
        data,
        _registered_catalog(routes),
        is_completion=_route_is_completion,
    )


def auto_mode_from_readonly_snapshot(
    data: Any,
    snapshot: ReadOnlyRoutingSnapshot,
) -> AutoMode | None:
    """Build auto mode from a parsed registry and an immutable ``ReadOnlyRoutingSnapshot``."""

    def _view_is_completion(model_id: str) -> bool:
        view: PublishedModelView | None = snapshot.resolve_chat_or_completion(model_id)
        if view is None:
            return False
        if view.model_type == "completion":
            return True
        return bool(view.active_endpoints) and is_completion_model(
            ep.config for ep in view.active_endpoints
        )

    return _auto_mode_from_catalog(
        data,
        _registered_catalog_from_snapshot(snapshot),
        is_completion=_view_is_completion,
    )


def session_key(
    user_ctx: dict[str, Any] | None,
    declared: SessionIdentity | None,
    opening_fingerprint: str | None,
) -> tuple[Hashable, str] | None:
    """Return the key a request's session state is stored under, and its source.

    The key is the caller, the session the client declared, and the opening of
    the conversation (``conversation_fingerprint`` of the messages alone):

    - The caller, because a session id is the client's own claim; without it
      one caller could steer another's session.
    - The opening, because one declared session carries several conversations.
      Claude Code sends its subagents and its title and safety calls under the
      session of the main conversation. Keyed by the session alone, a subagent
      starting would move the main conversation's model in the middle of its
      tool loop.
    - With no declared session, the opening alone identifies the conversation,
      as OpenRouter does.

    Returns ``None`` when neither is available: the request is ranked on its own
    and nothing is stored.
    """
    if declared is None and opening_fingerprint is None:
        return None
    ctx = user_ctx or {}
    caller = (ctx.get("user_id") or "anonymous", ctx.get("agent_grant_id"))
    key = (
        *caller,
        declared.session_id if declared is not None else None,
        opening_fingerprint,
    )
    return key, ("declared" if declared is not None else "conversation")


def openai_features(
    messages: Sequence[dict[str, Any]],
    *,
    tools: Any,
    response_format: Any,
    max_tokens: int | None,
    required_modalities: frozenset[str],
) -> RequestFeatures:
    """Describe a Chat Completions request.

    A conversation whose last message is a tool result is in the model's tool
    loop; anything else is a new turn.
    """
    last = messages[-1] if messages else None
    in_tool_loop = isinstance(last, dict) and last.get("role") == "tool"
    return RequestFeatures(
        prompt_tokens=estimate_prefill_tokens(
            messages, tools=tools, response_format=response_format
        ),
        turn=TurnKind.TOOL_CONTINUATION if in_tool_loop else TurnKind.NEW_TURN,
        max_tokens=max_tokens,
        input_modalities=frozenset({"text"}) | required_modalities,
        uses_tools=bool(tools),
    )


def _anthropic_blocks(messages: Any) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(role, block)`` for every content block, a tool result's own blocks included."""
    found: list[tuple[str, dict[str, Any]]] = []
    for message in messages if isinstance(messages, list) else ():
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            continue
        role = message.get("role")
        for block in message["content"]:
            if not isinstance(block, dict):
                continue
            found.append((role, block))
            if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
                found.extend((role, inner) for inner in block["content"] if isinstance(inner, dict))
    return found


def anthropic_features(
    body: dict[str, Any], *, prompt_tokens: int, side_call: bool
) -> RequestFeatures:
    """Describe an Anthropic Messages request.

    The request is in the tool loop when its last message is a user message
    carrying a tool result. Claude Code adds its reminders to that message as
    text blocks, and a user who interrupts a tool sends the interrupted result
    with their text; both read as the loop going on. That errs toward keeping
    the session's model, which at worst defers a switch to the next turn, and
    never toward moving it in the middle of a loop.

    Images count wherever they are, tool results included: that is how a
    coding agent reads a screenshot.
    """
    messages = body.get("messages")
    last = messages[-1] if isinstance(messages, list) and messages else None
    in_tool_loop = (
        isinstance(last, dict)
        and last.get("role") == "user"
        and any(block.get("type") == "tool_result" for _, block in _anthropic_blocks([last]))
    )
    if side_call:
        turn = TurnKind.SIDE_CALL
    elif in_tool_loop:
        turn = TurnKind.TOOL_CONTINUATION
    else:
        turn = TurnKind.NEW_TURN
    has_image = any(block.get("type") == "image" for _, block in _anthropic_blocks(messages))
    max_tokens = body.get("max_tokens")
    return RequestFeatures(
        prompt_tokens=prompt_tokens,
        turn=turn,
        max_tokens=max_tokens if isinstance(max_tokens, int) else None,
        input_modalities=frozenset({"text", "image"} if has_image else {"text"}),
        uses_tools=bool(body.get("tools")),
    )


def apply_to_chat_request(selection: AutoSelection, payload: Any, intent: ReasoningIntent) -> None:
    """Rewrite a parsed Chat Completions request for the chosen model.

    The model goes on the payload as well as the handler's own variable: the
    request's routing record, and from it the price lookup, read the payload.
    """
    payload.model = selection.model_id
    effort = selection.candidate.reasoning_effort
    if effort is not None and not intent.is_explicit:
        payload.reasoning_effort = effort
        selection.effort_applied = True


def apply_to_anthropic_body(
    selection: AutoSelection, body: dict[str, Any], intent: ReasoningIntent
) -> None:
    """Rewrite an Anthropic Messages body for the chosen model.

    The candidate's effort is written as ``output_config.effort``, the field
    Claude Code itself uses, so it takes the same path and the same per-model
    check as an effort the client chose (``_apply_reasoning_effort``).
    """
    body["model"] = selection.model_id
    effort = selection.candidate.reasoning_effort
    output_config = body.get("output_config")
    if effort is None or intent.is_explicit:
        return
    if output_config is None:
        body["output_config"] = {"effort": effort}
    elif isinstance(output_config, dict):
        output_config["effort"] = effort
    else:
        return
    selection.effort_applied = True


def served_model_names(configs: Sequence[ModelConfig], *extra: str) -> frozenset[str]:
    """Return every name a model goes by, from its route's adapter configs.

    Its id, aliases and display name, and the model id each upstream knows it
    by, which an upstream's own error message may quote. Names shorter than
    three characters are left out: replacing them would mangle unrelated text.
    """
    names: set[str] = set(extra)
    for cfg in configs:
        names.update((cfg.id, cfg.name, cfg.provider_model_id or "", *(cfg.aliases or ())))
    return frozenset(name for name in names if len(name) >= 3)


def hide_served_model(selection: AutoSelection, *also: ModelConfig) -> None:
    """Keep the model serving this request out of every error message the caller gets.

    Publishes the served model's names for ``serving.exceptions.conceal_served_model``,
    which every user-facing error text passes through. ``also`` adds the configs
    of a model the request moved on to after selection, such as the small-call
    reroute's target.
    """
    current = req_ctx.get().get(req_ctx.CONCEALED_MODEL)
    names = set(current[1]) if current else set(selection.served_names)
    names |= served_model_names(also)
    req_ctx.update({req_ctx.CONCEALED_MODEL: (selection.requested, frozenset(names))})


_SSE_EOL_RE = re.compile(rb"\r\n|\n|\r")
_NON_METADATA_SSE_EVENTS = frozenset(
    {
        "ping",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    }
)


def _split_sse_lines_with_eol(data: bytes) -> list[tuple[bytes, bytes]]:
    """Split *data* into ``(line_without_eol, eol)`` pairs across CRLF, LF, and CR."""
    lines: list[tuple[bytes, bytes]] = []
    pos = 0
    for match in _SSE_EOL_RE.finditer(data):
        start, end = match.span()
        lines.append((data[pos:start], data[start:end]))
        pos = end
    if pos < len(data):
        lines.append((data[pos:], b""))
    return lines


class AnthropicStreamModelRenamer:
    """Rename the model in an Anthropic event stream's ``message_start`` and ``error`` events.

    The stream is forwarded as the upstream sends it, and its ``message_start``
    event names the model that serves the request while an in-stream ``error``
    event may quote that model in ``error.message``. This rewrites
    ``message_start.message.model`` once and conceals served model names inside
    SSE ``error`` event messages without touching generated content deltas.
    """

    def __init__(self, model: str, served_names: Iterable[str] = ()):
        """Rename to ``model``, concealing ``served_names`` in SSE error messages."""
        self._model = model
        self._started_renamed = False
        self._served_names: tuple[str, ...] = tuple(
            sorted(
                {name for name in served_names if isinstance(name, str) and len(name) >= 3},
                key=len,
                reverse=True,
            )
        )

    def _conceal_error_text(self, message: str) -> str:
        concealed = conceal_served_model(message)
        for name in self._served_names:
            concealed = re.sub(
                rf"(?<![\w./-]){re.escape(name)}(?![\w/-]|\.\w)",
                self._model,
                concealed,
                flags=re.IGNORECASE,
            )
        return concealed

    def _rewrite_block(self, block: list[tuple[bytes, bytes]]) -> bytes | None:
        sse_event_name: str | None = None
        data_parts: list[bytes] = []
        first_data_idx: int | None = None
        last_data_eol = b""
        for idx, (raw_line, eol) in enumerate(block):
            line = raw_line[3:] if idx == 0 and raw_line.startswith(b"\xef\xbb\xbf") else raw_line
            if line.startswith(b"event:"):
                sse_event_name = line[6:].decode("utf-8", errors="replace").strip()
            elif line.startswith(b"data:"):
                payload_part = line[5:]
                if payload_part.startswith(b" "):
                    payload_part = payload_part[1:]
                data_parts.append(payload_part)
                if first_data_idx is None:
                    first_data_idx = idx
                last_data_eol = eol

        if first_data_idx is None:
            return None

        joined_data = b"\n".join(data_parts)
        is_non_metadata = self._started_renamed and sse_event_name in _NON_METADATA_SSE_EVENTS
        if (
            is_non_metadata
            and b"error" not in joined_data
            and b"\\u0065" not in joined_data
            and b"\\u0045" not in joined_data
        ):
            return None

        try:
            data = json.loads(joined_data)
        except ValueError:
            return None
        except RecursionError:
            if is_non_metadata:
                return None
            raise
        if not isinstance(data, dict):
            return None

        event_type = data.get("type")
        block_changed = False
        if not self._started_renamed and "message_start" in (event_type, sse_event_name):
            message = data.get("message")
            if isinstance(message, dict):
                message["model"] = self._model
                self._started_renamed = True
                block_changed = True
        elif "error" in (event_type, sse_event_name):
            err = data.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                updated = self._conceal_error_text(err["message"])
                if updated != err["message"]:
                    err["message"] = updated
                    block_changed = True
            elif isinstance(err, str):
                updated = self._conceal_error_text(err)
                if updated != err:
                    data["error"] = updated
                    block_changed = True

        if not block_changed:
            return None

        rebuilt: list[bytes] = []
        for idx, (raw_line, eol) in enumerate(block):
            line = raw_line[3:] if idx == 0 and raw_line.startswith(b"\xef\xbb\xbf") else raw_line
            if line.startswith(b"data:"):
                if idx == first_data_idx:
                    prefix = (
                        b"\xef\xbb\xbf"
                        if idx == 0 and raw_line.startswith(b"\xef\xbb\xbf")
                        else b""
                    )
                    rebuilt.append(
                        prefix + b"data: " + json.dumps(data).encode("utf-8") + last_data_eol
                    )
            else:
                rebuilt.append(raw_line + eol)
        return b"".join(rebuilt)

    def feed(self, events: bytes) -> bytes:
        """Return ``events``, the next whole events of the stream, renamed."""
        if self._started_renamed and b"error" not in events and b"\\u" not in events:
            return events
        out_parts: list[bytes] = []
        block: list[tuple[bytes, bytes]] = []
        changed = False

        def _flush_block() -> None:
            nonlocal changed
            if not block:
                return
            rewritten = self._rewrite_block(block)
            if rewritten is None:
                for line, eol in block:
                    out_parts.append(line + eol)
            else:
                out_parts.append(rewritten)
                changed = True
            block.clear()

        for line, eol in _split_sse_lines_with_eol(events):
            if not line:
                _flush_block()
                out_parts.append(eol)
            else:
                block.append((line, eol))
        _flush_block()
        return b"".join(out_parts) if changed else events


_THINKING_BLOCK_TYPES = ("thinking", "redacted_thinking")


def strip_foreign_thinking(selection: AutoSelection, body: dict[str, Any]) -> int:
    """Remove thinking another model may have written from an Anthropic body.

    Only for a body forwarded as it is to an Anthropic-native upstream; the
    OpenAI translator sends thinking text as ``reasoning_content``, which no
    signature guards. Such an upstream checks
    a thinking block's signature, and one written by another model -- or by the
    translator, which signs nothing -- is not its own. Applies once the session
    has changed models: until then every block in the history is the session
    model's.

    The last assistant message keeps its thinking while the session stays on its
    model in a tool loop: it is the current model's, and an upstream with
    thinking enabled requires it there.

    Returns the number of blocks removed. An assistant message left empty is
    dropped; the upstream joins the user messages either side of it.
    """
    if selection.switches == 0:
        return 0
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0
    keep_index = None
    if (
        selection.turn is TurnKind.TOOL_CONTINUATION
        and selection.decision.session_action is SessionAction.KEEP
    ):
        keep_index = max(
            (
                index
                for index, message in enumerate(messages)
                if isinstance(message, dict) and message.get("role") == "assistant"
            ),
            default=None,
        )
    removed = 0
    kept: list[Any] = []
    for index, message in enumerate(messages):
        if (
            index == keep_index
            or not isinstance(message, dict)
            or message.get("role") != "assistant"
            or not isinstance(message.get("content"), list)
        ):
            kept.append(message)
            continue
        content = message["content"]
        remaining = [
            block
            for block in content
            if not (isinstance(block, dict) and block.get("type") in _THINKING_BLOCK_TYPES)
        ]
        removed += len(content) - len(remaining)
        if remaining:
            kept.append({**message, "content": remaining})
    if removed:
        body["messages"] = kept
    return removed
