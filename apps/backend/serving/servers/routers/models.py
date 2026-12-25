"""OpenRouter-compatible models listing routes.

This module exposes endpoints that return a consolidated list of models in an
OpenRouter/OpenAI-compatible schema:

- `/models`
- `/openrouter/models`
- `/v1/models`

The router aggregates multiple backend adapters per logical model and reports
conservative capabilities (e.g., minimum context length, intersection of
sampling parameters). The response is deterministic across concurrent requests;
for example, the `created` field is frozen at import time.

Anthropic-family clients that send an ``anthropic-version`` header (or a
``User-Agent`` starting with ``anthropic-`` / ``claude-cli`` / ``claude-sdk``)
receive the Anthropic list-models response shape from ``/v1/models``.
The dedicated ``/anthropic/v1/models`` route always returns that shape.

While auto mode is on, the auto models (``auto``, ``auto-<tier>``) are listed
after the models, each to a caller who may use any of its tier's models.

A completion model (catalog ``model_type: completion``, no chat template)
answers ``/v1/completions`` only: it is marked ``supported_features:
["completions"]`` in the OpenAI/OpenRouter shape, as an embedding model is
marked ``["embeddings"]``, and left out of the Anthropic shape, whose clients
send Messages.

Each model also says which reasoning-effort values its routes deliver
(``serving.model_effort_capabilities``): ``reasoning.supported_efforts`` in the
OpenAI/OpenRouter shape, ``capabilities.effort`` in the Anthropic one. Where the
configuration does not settle it -- and for auto models, whose selection picks
the model per request -- nothing is claimed: ``reasoning`` is ``null`` and
``capabilities`` is absent.
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse

from routing.endpoints import is_lab_route
from routing.model_selection import AUTO_MODEL_ID, AUTO_MODEL_PREFIX
from serving.accounting import get_accounting_policy, money_decimal
from serving.auto_mode import AutoMode, auto_mode_enabled, candidate_info
from serving.config.runtime_settings import get_runtime_settings
from serving.model_access import model_access_denial, model_view_access_denial
from serving.model_effort_capabilities import (
    anthropic_capabilities,
    model_reasoning,
)
from serving.pricing import PricingUnavailableError, effective_pricing, effective_pricing_usd
from serving.protocols.text_completions import is_completion_model
from serving.routing_runtime.view import resolve_readonly_routing_snapshot
from serving.schemas import ModelItem, ModelList
from serving.servers.auth import (
    _anonymous_context,
    _on_behalf_route,
    optional_verify_api_key,
    verify_api_key_for_balance,
)
from serving.servers.concurrency import effective_user_concurrency, scope_concurrency_limits
from serving.servers.deps import (
    get_auto_mode,
    get_embedding_adapters,
    get_model_visibility_resolver,
    get_router,
    get_user_concurrency_limiter,
)

if TYPE_CHECKING:
    from serving.routing_runtime.view import ReadOnlyRoutingSnapshot

router = APIRouter()


def _catalog_pricing(config: Any, *, usd: bool = False) -> dict[str, str]:
    try:
        pricing = (effective_pricing_usd(config) if usd else effective_pricing(config)) or {}
    except PricingUnavailableError:
        # A missing official quote is unknown, never a free rate. Keep the
        # model discoverable while inference fails before creating usage.
        return {}
    # Listed as text, as the catalog's examples write prices. A catalog that
    # writes them as JSON numbers is accepted and billed from (the cost reads
    # each with float()), and one such model made the whole listing a 500.
    return {str(key): str(value) for key, value in pricing.items()}


# Fixed creation timestamp captured at import time to ensure
# deterministic responses across concurrent requests.
CREATED_TS = int(time.time())

# ISO-8601 timestamp used for the Anthropic ``created_at`` field.
_CREATED_AT_ISO = "1970-01-01T00:00:00Z"


def _is_anthropic_client(request: Request) -> bool:
    """Return True when the request looks like it comes from an Anthropic-family client.

    Detection rules (checked in order):
    - ``anthropic-version`` header is present, or
    - ``User-Agent`` starts with ``anthropic-``, ``claude-cli``, or ``claude-sdk``.
    """
    if request.headers.get("anthropic-version"):
        return True
    ua = (request.headers.get("user-agent") or "").lower()
    return ua.startswith(("anthropic-", "claude-cli", "claude-sdk"))


async def _listed_for(
    route: Any,
    model_id: str,
    user_ctx: dict[str, Any] | None,
    model_visibility_resolver: Any | None,
) -> bool:
    """Return whether a model listing shows ``route`` to ``user_ctx``.

    The inference surfaces' own access check, except that a listing does not
    apply an inference grant's model list.
    """
    denial = await model_access_denial(
        route,
        model_id,
        user_ctx,
        visibility_resolver=model_visibility_resolver,
        grant_scope=False,
    )
    return denial is None


async def _listed_for_view(
    view: Any,
    user_ctx: dict[str, Any] | None,
    model_visibility_resolver: Any | None,
) -> bool:
    """Return whether a model listing shows immutable ``view`` to ``user_ctx``."""
    denial = await model_view_access_denial(
        view,
        user_ctx,
        visibility_resolver=model_visibility_resolver,
        grant_scope=False,
    )
    return denial is None


async def _auto_models_for(
    auto_mode: AutoMode | None,
    router_exec: Any,
    model_visibility_resolver: Any | None,
    user_ctx: dict[str, Any] | None,
    *,
    app_services: Any | None = None,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
) -> list[tuple[str, str, list[Any]]]:
    """Return ``(id, tier, configs)`` for each auto model listed to ``user_ctx``.

    An auto model is listed while auto mode is on and the caller may use at
    least one of its tier's models, by the listings' own rule (no grant scope).
    ``configs`` are the adapter configs of those models.
    """
    if auto_mode is None or not await auto_mode_enabled():
        return []
    profiles = auto_mode.config.profiles
    names = [AUTO_MODEL_ID, *(f"{AUTO_MODEL_PREFIX}{name}" for name in profiles)]
    listed: list[tuple[str, str, list[Any]]] = []
    for name in names:
        reachable = await auto_mode.reachable(
            name,
            router_exec,
            user_ctx,
            model_visibility_resolver,
            grant_scope=False,
            app_services=app_services,
            routing_snapshot=routing_snapshot,
        )
        if not reachable:
            continue
        if routing_snapshot is not None:
            configs = [
                ep.config
                for model_id in reachable
                if (view := routing_snapshot.resolve_chat_or_completion(model_id)) is not None
                for ep in view.active_endpoints
            ]
            if not configs:
                continue
        else:
            configs = [
                adapter.config
                for model_id in reachable
                for adapter, _ in router_exec.routes[model_id].adapters
            ]
        listed.append((name, auto_mode.config.resolve(name).name, configs))
    return listed


def _auto_model_item(model_id: str, tier: str, configs: list[Any]) -> ModelItem:
    """Describe an auto model by what its tier's models offer between them.

    What selection routes on is offered when any model has it: a request is
    sent to a model with the window, the input kind or the tools it needs. The
    rest is offered only when every model has it, since any of them may serve.
    """
    by_model: dict[str, list[Any]] = {}
    for cfg in configs:
        by_model.setdefault(cfg.id, []).append(cfg)
    infos = [candidate_info(model_configs) for model_configs in by_model.values()]
    quantizations = {cfg.quantization for cfg in configs}
    features: list[str] = []
    if any(info.supports_tools for info in infos):
        features.append("tools")
    if all(cfg.supports_structured_output for cfg in configs):
        features.extend(["json_mode", "structured_outputs"])
    return ModelItem(
        id=model_id,
        name=f"Auto ({tier})",
        created=CREATED_TS,
        owned_by="auto",
        input_modalities=sorted(set().union(*(info.input_modalities for info in infos))),
        output_modalities=["text"],
        quantization=quantizations.pop() if len(quantizations) == 1 else "mixed",
        context_length=max(info.context_length for info in infos),
        max_output_length=max(info.max_output_length for info in infos),
        pricing={},
        supported_sampling_parameters=sorted(
            set.intersection(*(set(cfg.supported_params) for cfg in configs))
        ),
        supported_features=features,
        on_demand=any(cfg.on_demand for cfg in configs),
    )


async def _format_anthropic_model_list(
    router_exec: Any,
    model_visibility_resolver: Any | None = None,
    user_ctx: dict[str, Any] | None = None,
    auto_mode: AutoMode | None = None,
    *,
    app_services: Any | None = None,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
) -> dict:
    """Build the Anthropic GET /v1/models response shape from the model registry.

    Returns a dict with ``data``, ``has_more``, ``first_id``, and ``last_id``
    keys matching the Anthropic list-models API response.
    """
    snapshot = (
        routing_snapshot
        if routing_snapshot is not None
        else resolve_readonly_routing_snapshot(app_services, router_exec)
    )
    data: list[dict] = []
    emitted: set[str] = set()
    if snapshot is not None:
        for _model_id, view in snapshot.chat_entries():
            configs = [ep.config for ep in view.active_endpoints]
            # A completion model takes no Messages request.
            if not configs or view.model_type == "completion" or is_completion_model(configs):
                continue
            if not await _listed_for_view(view, user_ctx, model_visibility_resolver):
                continue
            primary = configs[0]
            canonical_id = primary.id
            if canonical_id in emitted:
                continue
            emitted.add(canonical_id)
            entry: dict[str, Any] = {
                "type": "model",
                "id": canonical_id,
                "display_name": primary.name or canonical_id,
                "created_at": _CREATED_AT_ISO,
            }
            capabilities = anthropic_capabilities(model_reasoning(view).levels)
            if capabilities is not None:
                entry["capabilities"] = capabilities
            data.append(entry)
    else:
        for model_id, route in tuple(router_exec.routes.items()):
            configs = [adapter.config for adapter, _ in route.adapters]
            # A completion model takes no Messages request.
            if not configs or is_completion_model(configs):
                continue
            if not await _listed_for(route, model_id, user_ctx, model_visibility_resolver):
                continue
            primary = configs[0]
            canonical_id = primary.id
            if canonical_id in emitted:
                continue
            emitted.add(canonical_id)
            entry = {
                "type": "model",
                "id": canonical_id,
                "display_name": primary.name or canonical_id,
                "created_at": _CREATED_AT_ISO,
            }
            capabilities = anthropic_capabilities(model_reasoning(route).levels)
            if capabilities is not None:
                entry["capabilities"] = capabilities
            data.append(entry)
    for model_id, tier, _configs in await _auto_models_for(
        auto_mode,
        router_exec,
        model_visibility_resolver,
        user_ctx,
        app_services=app_services,
        routing_snapshot=snapshot,
    ):
        data.append(
            {
                "type": "model",
                "id": model_id,
                "display_name": f"Auto ({tier})",
                "created_at": _CREATED_AT_ISO,
            }
        )
    return {
        "data": data,
        "has_more": False,
        "first_id": data[0]["id"] if data else None,
        "last_id": data[-1]["id"] if data else None,
    }


@router.get("/models")
@router.get("/openrouter/models")
@router.get("/v1/models")
async def list_models(
    request: Request,
    router_exec=Depends(get_router),
    embedding_adapters: dict[str, Any] = Depends(get_embedding_adapters),
    model_visibility_resolver=Depends(get_model_visibility_resolver),
    user_ctx: dict | None = Depends(optional_verify_api_key),
    auto_mode: AutoMode | None = Depends(get_auto_mode),
):
    """List available models with metadata similar to OpenRouter schema.

    When multiple adapters are registered for a model, the server advertises
    conservative limits (minimum across adapters) to ensure compatibility
    regardless of the routed backend.

    Anthropic-family clients calling ``/v1/models`` receive the Anthropic list
    response shape instead.  The ``/models`` and ``/openrouter/models`` paths
    always return the OpenAI/OpenRouter shape.
    """
    app_services = getattr(request.app.state, "services", None)
    if request.url.path == "/v1/models" and _is_anthropic_client(request):
        return JSONResponse(
            await _format_anthropic_model_list(
                router_exec,
                model_visibility_resolver,
                user_ctx,
                auto_mode,
                app_services=app_services,
            )
        )
    return await _build_model_list_async(
        router_exec,
        embedding_adapters,
        model_visibility_resolver,
        user_ctx=user_ctx,
        auto_mode=auto_mode,
        app_services=app_services,
    )


@router.get("/anthropic/v1/models")
async def list_models_anthropic(
    request: Request,
    router_exec=Depends(get_router),
    model_visibility_resolver=Depends(get_model_visibility_resolver),
    user_ctx: dict | None = Depends(optional_verify_api_key),
    auto_mode: AutoMode | None = Depends(get_auto_mode),
):
    """Return the Anthropic-format model list (always).

    Mirrors the Anthropic GET /v1/models response shape unconditionally,
    regardless of request headers or User-Agent.
    """
    return JSONResponse(
        await _format_anthropic_model_list(
            router_exec,
            model_visibility_resolver,
            user_ctx,
            auto_mode,
            app_services=getattr(request.app.state, "services", None),
        )
    )


async def _build_model_list_async(
    router_exec: Any,
    embedding_adapters: dict[str, Any],
    model_visibility_resolver: Any | None = None,
    user_ctx: dict[str, Any] | None = None,
    auto_mode: AutoMode | None = None,
    *,
    app_services: Any | None = None,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
) -> ModelList:
    """Build the model catalog visible to ``user_ctx``, with runtime overrides if any.

    The auto models are listed only when ``auto_mode`` is passed: ``/v1/models``
    passes it, the console's own list does not.
    """
    snapshot = (
        routing_snapshot
        if routing_snapshot is not None
        else resolve_readonly_routing_snapshot(app_services, router_exec)
    )
    models: list[ModelItem] = []
    emitted_ids: set[str] = set()

    if snapshot is not None:
        for model_id, view in snapshot.chat_entries():
            configs = [ep.config for ep in view.active_endpoints]
            if not configs:
                continue
            if not await _listed_for_view(view, user_ctx, model_visibility_resolver):
                continue

            context_length = min(cfg.context_length for cfg in configs)
            max_output_length = min(cfg.max_output_length for cfg in configs)

            supported_params_sets = [set(cfg.supported_params) for cfg in configs]
            if supported_params_sets:
                supported_sampling_parameters = sorted(set.intersection(*supported_params_sets))
            else:
                supported_sampling_parameters = []

            supported_features: list[str] = []
            if view.model_type == "completion" or is_completion_model(configs):
                supported_features.append("completions")
            else:
                if any(cfg.supports_tools for cfg in configs):
                    supported_features.append("tools")
                if any(cfg.supports_structured_output for cfg in configs):
                    supported_features.append("json_mode")
                    supported_features.append("structured_outputs")

            primary_cfg = next(
                (ep.config for ep in view.active_endpoints if not ep.is_lab_route),
                configs[0],
            )
            canonical_id = primary_cfg.id
            if canonical_id in emitted_ids:
                continue
            emitted_ids.add(canonical_id)

            model_entry = ModelItem(
                id=canonical_id,
                name=primary_cfg.name,
                created=CREATED_TS,
                owned_by=primary_cfg.provider,
                input_modalities=primary_cfg.input_modalities,
                output_modalities=primary_cfg.output_modalities,
                quantization=primary_cfg.quantization,
                context_length=context_length,
                max_output_length=max_output_length,
                pricing=_catalog_pricing(primary_cfg, usd=True),
                prices=_catalog_pricing(primary_cfg),
                supported_sampling_parameters=supported_sampling_parameters,
                supported_features=supported_features,
                on_demand=any(cfg.on_demand for cfg in configs),
                reasoning=model_reasoning(view).openai(),
            )
            if model_id != canonical_id:
                model_entry.openrouter = {"slug": model_id}
            models.append(model_entry)
    else:
        for model_id, route in tuple(router_exec.routes.items()):
            configs = [adapter.config for adapter, _ in route.adapters]
            if not configs:
                continue
            if not await _listed_for(route, model_id, user_ctx, model_visibility_resolver):
                continue

            # Conservative limits across all adapters for this model
            context_length = min(cfg.context_length for cfg in configs)
            max_output_length = min(cfg.max_output_length for cfg in configs)

            # Intersection of supported sampling params across adapters
            supported_params_sets = [set(cfg.supported_params) for cfg in configs]
            if supported_params_sets:
                supported_sampling_parameters = sorted(set.intersection(*supported_params_sets))
            else:
                supported_sampling_parameters = []

            # Supported features per OpenRouter provider doc
            supported_features = []
            if is_completion_model(configs):
                # No chat template: the model answers /v1/completions only, and
                # the chat features do not apply. The counterpart of the embedding
                # models' marker below.
                supported_features.append("completions")
            else:
                if any(cfg.supports_tools for cfg in configs):
                    supported_features.append("tools")
                if any(cfg.supports_structured_output for cfg in configs):
                    supported_features.append("json_mode")
                    supported_features.append("structured_outputs")

            # Use the first config for display name/provider/pricing as canonical:
            # the first one interactive requests can reach. A lab route serves
            # batch work only, so it describes the model only when it has nothing else.
            primary_cfg = next(
                (adapter.config for adapter, _ in route.adapters if not is_lab_route(adapter)),
                configs[0],
            )
            canonical_id = primary_cfg.id
            if canonical_id in emitted_ids:
                # Skip aliases; only emit one entry per canonical model id
                continue
            emitted_ids.add(canonical_id)

            model_entry = ModelItem(
                id=canonical_id,
                name=primary_cfg.name,
                created=CREATED_TS,
                owned_by=primary_cfg.provider,
                input_modalities=primary_cfg.input_modalities,
                output_modalities=primary_cfg.output_modalities,
                quantization=primary_cfg.quantization,
                context_length=context_length,
                max_output_length=max_output_length,
                pricing=_catalog_pricing(primary_cfg, usd=True),
                prices=_catalog_pricing(primary_cfg),
                supported_sampling_parameters=supported_sampling_parameters,
                supported_features=supported_features,
                # Any adapter marking the model on-demand makes the whole model
                # on-demand: a probe that hits the lazy route still pins its GPU.
                on_demand=any(cfg.on_demand for cfg in configs),
                reasoning=model_reasoning(route).openai(),
            )
            # Optional OpenRouter-specific metadata
            if model_id != canonical_id:
                model_entry.openrouter = {"slug": model_id}
            models.append(model_entry)

    for auto_id, tier, configs in await _auto_models_for(
        auto_mode,
        router_exec,
        model_visibility_resolver,
        user_ctx,
        app_services=app_services,
        routing_snapshot=snapshot,
    ):
        models.append(_auto_model_item(auto_id, tier, configs))

    # Append only embedding models with a registry access gate. The adapter
    # table alone is insufficient evidence that the model is published or
    # visible to this caller.
    emb_seen: set[str] = set()
    if snapshot is not None:
        for _model_id, view in snapshot.embedding_entries():
            cfg = view.primary_embedding_config
            if cfg is None:
                continue
            canonical_id = cfg.id
            if canonical_id in emb_seen or canonical_id in emitted_ids:
                continue
            if not await _listed_for_view(view, user_ctx, model_visibility_resolver):
                continue
            emb_seen.add(canonical_id)
            models.append(
                ModelItem(
                    id=canonical_id,
                    name=cfg.name,
                    created=CREATED_TS,
                    owned_by=cfg.provider,
                    input_modalities=cfg.input_modalities,
                    output_modalities=cfg.output_modalities,
                    quantization=cfg.quantization,
                    context_length=cfg.context_length,
                    max_output_length=cfg.max_output_length,
                    pricing=_catalog_pricing(cfg, usd=True),
                    prices=_catalog_pricing(cfg),
                    supported_features=["embeddings"],
                    on_demand=cfg.on_demand,
                )
            )
    else:
        for _model_id, adapter in embedding_adapters.items():
            cfg = getattr(adapter, "config", None)
            if not cfg:
                continue
            canonical_id = cfg.id
            if canonical_id in emb_seen or canonical_id in emitted_ids:
                continue
            embedding_route = getattr(router_exec, "embedding_routes", {}).get(_model_id)
            if embedding_route is None or not await _listed_for(
                embedding_route, _model_id, user_ctx, model_visibility_resolver
            ):
                continue
            emb_seen.add(canonical_id)
            models.append(
                ModelItem(
                    id=canonical_id,
                    name=cfg.name,
                    created=CREATED_TS,
                    owned_by=cfg.provider,
                    input_modalities=cfg.input_modalities,
                    output_modalities=cfg.output_modalities,
                    quantization=cfg.quantization,
                    context_length=cfg.context_length,
                    max_output_length=cfg.max_output_length,
                    pricing=_catalog_pricing(cfg, usd=True),
                    prices=_catalog_pricing(cfg),
                    # The catalog lists embedding models beside chat models with
                    # the same modality defaults; this is the one signal a client
                    # has that the model answers /v1/embeddings, not chat.
                    supported_features=["embeddings"],
                    on_demand=cfg.on_demand,
                )
            )

    return ModelList(data=models)


@router.get("/v1/key")
async def describe_key(
    request: Request,
    user_ctx: dict[str, Any] = Depends(verify_api_key_for_balance),
    x_on_behalf_of: str | None = Header(None, alias="X-On-Behalf-Of"),
    limiter=Depends(get_user_concurrency_limiter),
    runtime_settings=Depends(get_runtime_settings),
) -> dict[str, Any]:
    """Describe the calling API key: project, models, budgets, concurrency and spend.

    ``concurrency.max_in_flight`` is the effective in-flight cap the limiter
    enforces for this key (the tighter of the attributed user's cap and any
    shared project cap), or ``null`` when unlimited. The project slot is shared
    across all keys in the project. ``X-On-Behalf-Of`` is refused (400), as on
    every route that takes no request made on a user's behalf
    (:data:`serving.auth.on_behalf.ROUTES`): the key described is the caller's own.
    When no limiter is configured, inference is unguarded and the cap is
    ``null``.
    """
    from serving import quota

    _on_behalf_route(request, x_on_behalf_of)

    key_allowed = user_ctx.get("key_allowed_models")
    project_allowed = user_ctx.get("project_allowed_models")
    if key_allowed is None and project_allowed is None:
        models: list[str] | None = None
    elif key_allowed is None:
        models = list(project_allowed or [])
    elif project_allowed is None:
        models = list(key_allowed or [])
    else:
        models = [model for model in key_allowed if model in set(project_allowed)]

    account_daily = float(user_ctx.get("quota_daily_cost_usd") or 0.0)
    account_daily_spent = float(user_ctx.get("spent_today_usd") or 0.0)
    account_monthly = user_ctx.get("quota_monthly_cost_usd")
    account_month_spent = float(user_ctx.get("account_spent_month_usd") or 0.0)
    project_daily = user_ctx.get("project_budget_daily_usd")
    project_daily_spent = float(user_ctx.get("project_spent_today_usd") or 0.0)
    project_monthly = user_ctx.get("project_budget_monthly_usd")
    project_month_spent = float(user_ctx.get("project_spent_month_usd") or 0.0)

    concurrency_user = user_ctx if user_ctx.get("authenticated") else _anonymous_context()
    max_in_flight = None
    if limiter is not None:
        user_cap = await effective_user_concurrency(concurrency_user, runtime_settings)
        caps = [
            cap
            for cap in (
                user_cap,
                *(
                    capacity
                    for _scope, _key, capacity in scope_concurrency_limits(concurrency_user)
                ),
            )
            if cap > 0
        ]
        max_in_flight = min(caps, default=None)

    described: dict[str, Any] = {
        "key_prefix": user_ctx.get("key_prefix"),
        "project": {
            "id": user_ctx.get("project_id"),
            "name": user_ctx.get("project_name"),
        },
        "models": models,
        "concurrency": {
            "max_in_flight": max_in_flight,
        },
        "budgets": {
            "key": {
                window: (
                    None
                    if user_ctx.get(limit) is None
                    else {
                        "limit_usd": float(user_ctx[limit]),
                        "spent_usd": float(user_ctx.get(spend) or 0),
                        "remaining_usd": max(
                            0.0, float(user_ctx[limit]) - float(user_ctx.get(spend) or 0)
                        ),
                    }
                )
                for window, limit, spend in (
                    ("day", "budget_daily_usd", "key_spent_today_usd"),
                    ("month", "budget_monthly_usd", "key_spent_month_usd"),
                )
            },
            "account": {
                "day": {
                    "limit_usd": account_daily,
                    "spent_usd": account_daily_spent,
                    "remaining_usd": max(0.0, account_daily - account_daily_spent),
                },
                "month": (
                    None
                    if account_monthly is None
                    else {
                        "limit_usd": float(account_monthly),
                        "spent_usd": account_month_spent,
                        "remaining_usd": max(0.0, float(account_monthly) - account_month_spent),
                    }
                ),
            },
            "project": {
                "day": (
                    None
                    if project_daily is None
                    else {
                        "limit_usd": float(project_daily),
                        "spent_usd": project_daily_spent,
                        "remaining_usd": max(0.0, float(project_daily) - project_daily_spent),
                    }
                ),
                "month": (
                    None
                    if project_monthly is None
                    else {
                        "limit_usd": float(project_monthly),
                        "spent_usd": project_month_spent,
                        "remaining_usd": max(0.0, float(project_monthly) - project_month_spent),
                    }
                ),
            },
        },
        "reset_at": {
            "day": quota.next_utc_midnight().isoformat(),
            "month": quota.next_utc_month_start().isoformat(),
        },
    }
    if get_accounting_policy().native:
        _add_native_budgets(described["budgets"], user_ctx)
        described["currency"] = get_accounting_policy().currency
    return described


def _add_native_budgets(budgets: dict[str, Any], user_ctx: dict[str, Any]) -> None:
    """Add ``limit``, ``spent`` and ``remaining`` in the ledger currency to each budget.

    The ``*_usd`` values stay their USD equivalents. The native amounts come
    from the context (:func:`serving.servers.auth.verify_api_key_for_balance`),
    exact; a spend the lookup did not carry reads its USD value at the rate.
    """
    policy = get_accounting_policy()
    sources = {
        ("key", "day"): ("budget_daily", "key_spent_today"),
        ("key", "month"): ("budget_monthly", "key_spent_month"),
        ("account", "day"): ("quota_daily_cost", "spent_today"),
        ("account", "month"): ("quota_monthly_cost", "account_spent_month"),
        ("project", "day"): ("project_budget_daily", "project_spent_today"),
        ("project", "month"): ("project_budget_monthly", "project_spent_month"),
    }
    for (scope, window), (limit_key, spent_key) in sources.items():
        entry = budgets[scope][window]
        if entry is None:
            continue
        limit = user_ctx.get(limit_key)
        limit = policy.from_usd(entry["limit_usd"]) if limit is None else money_decimal(limit)
        spent = user_ctx.get(spent_key)
        spent = policy.from_usd(entry["spent_usd"]) if spent is None else money_decimal(spent)
        entry.update(limit=limit, spent=spent, remaining=max(Decimal(0), limit - spent))
