"""The five batch targets: what each accepts, and the model it runs on.

A target is the inference surface a batch item runs through: ``chat``
(``/v1/chat/completions``), ``completions`` (``/v1/completions``),
``embeddings`` (``/v1/embeddings``), ``messages`` (the Anthropic Messages API)
and ``responses`` (``/v1/responses``). This module
decides, before anything is stored, whether an item's body is one the target
can run *as written*, and pins the canonical model it runs on (an alias is
resolved now, so a later remapping cannot make the item run something else).
Execution is :mod:`serving.batch.dispatch`.

The rule throughout: a parameter is either honoured or refused. Nothing is
dropped on the way to a provider without the caller knowing:

- ``chat`` and ``embeddings`` accept what the interactive endpoints accept.
- ``completions`` accepts what ``/v1/completions`` accepts: one prompt, sent
  to the engine untemplated, on a model with a batch route that serves text
  completions (a vLLM or SGLang engine); a model with none is refused.
- ``messages`` accepts a fixed set of parameters, content blocks and tool kinds
  (:data:`_NATIVE_TOP_LEVEL`, :data:`_NATIVE_BLOCKS`): server tools, Files API
  sources, containers, MCP servers, betas and a cache marker other than an
  ``ephemeral`` one with the default five-minute lifetime are refused until
  each is accepted on its own. A route
  served through an OpenAI-compatible adapter only translates a subset
  (:func:`openai_translation_problem`); a request outside it needs a native
  Anthropic adapter on the route. The same rule filters the candidates when
  the item runs (:class:`AdapterRequirement`): a fallback that could not serve
  the item faithfully is never used, and the item fails rather than degrades
  when no compatible candidate is left.
- ``responses`` is restricted to independent, non-streaming, unstored
  requests: ``store`` must be omitted or false, and ``previous_response_id``,
  ``conversation``, ``background`` and ``stream`` are refused, as are hosted
  tools the translation cannot carry.

Auto models are refused for every target: a batch names a specific model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from routing.endpoints import endpoint_id_for_adapter
from routing.model_selection import AUTO_MODEL_ID, AUTO_MODEL_PREFIX, is_auto_model_id
from serving.adapters.anthropic import (
    cache_marker_refusal,
    long_cache_lifetime,
    service_tier_refusal,
)
from serving.adapters.anthropic_aliases import resolve_anthropic_alias
from serving.adapters.base import LOGPROB_TOKEN_IDS, logprob_token_ids_refusal
from serving.adapters.reasoning_effort import declared_public_levels
from serving.auto_mode import auto_mode_for
from serving.batch.delivery import Pacer
from serving.batch.profiles import AnthropicProfile, profile_violation
from serving.config.batch_routes import (
    BATCH_ROUTE_UNAVAILABLE,
    any_batch_route,
    batch_lab_routes,
    batch_route_refusal,
    embedding_backends,
    route_batch_allowed,
    route_batch_paused,
    routes_paused,
)
from serving.model_access import (
    model_access_denial,
    model_view_access_denial,
    route_canonical_model_id,
)
from serving.protocols.reasoning import InvalidReasoning, parse_reasoning
from serving.protocols.request_limits import (
    chat_limit_problem,
    messages_limit_problem,
    responses_limit_problem,
)
from serving.protocols.responses_translator import (
    echo_problem,
    merge_leading_system_messages,
    responses_input_to_messages,
    responses_request_to_chat_params,
)
from serving.protocols.text_completions import (
    TextCompletionRequestError,
    chat_refusal,
    chat_request,
    completion_model,
    serves_text_completions,
    text_completion_refusal,
)
from serving.routing_runtime.reasoning import ReasoningRefusal, policy_for
from serving.routing_runtime.view import (
    PublishedModelView,
    ReadOnlyRoutingSnapshot,
    resolve_active_live_routing_table,
    resolve_readonly_model_view,
)
from serving.schemas import (
    ChatCompletionRequest,
    EmbeddingRequest,
    message_modalities,
    required_modalities,
)
from serving.servers.model_availability import model_not_found_detail
from serving.storage.batch_store import (
    TARGET_CHAT,
    TARGET_COMPLETIONS,
    TARGET_EMBEDDINGS,
    TARGET_MESSAGES,
    TARGET_RESPONSES,
)
from serving.utils.errors import echoed_value, summarize_validation_error
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from serving.protocols.reasoning import ReasoningIntent

logger = get_logger(__name__)

#: The ``url`` (inline) or ``endpoint`` (file) that names each target of
#: ``/v1/batches``. ``/v1/messages`` is this gateway's extension of the OpenAI
#: batch shape; a Messages batch also names its ``anthropic-version`` header.
TARGET_URLS: dict[str, str] = {
    "/v1/chat/completions": TARGET_CHAT,
    "/v1/completions": TARGET_COMPLETIONS,
    "/v1/embeddings": TARGET_EMBEDDINGS,
    "/v1/messages": TARGET_MESSAGES,
    "/v1/responses": TARGET_RESPONSES,
}
#: The endpoint each target is logged and described under.
TARGET_PATHS: dict[str, str] = {
    TARGET_CHAT: "/v1/chat/completions",
    TARGET_COMPLETIONS: "/v1/completions",
    TARGET_EMBEDDINGS: "/v1/embeddings",
    TARGET_RESPONSES: "/v1/responses",
    TARGET_MESSAGES: "/v1/messages",
}

# -- Anthropic Messages capabilities ---------------------------------------------

#: Top-level parameters a Messages batch item may carry on a native route.
_NATIVE_TOP_LEVEL = frozenset(
    {
        "model",
        "messages",
        "max_tokens",
        "system",
        "temperature",
        "top_p",
        "top_k",
        "stop_sequences",
        "stream",
        "tools",
        "tool_choice",
        "metadata",
        "thinking",
        "output_config",
        "service_tier",
    }
)
#: Content block types accepted in messages on a native route.
_NATIVE_BLOCKS = frozenset(
    {
        "text",
        "image",
        "document",
        "tool_use",
        "tool_result",
        "thinking",
        "redacted_thinking",
        "search_result",
    }
)
#: Top-level parameters an OpenAI-compatible route translates.
_TRANSLATED_TOP_LEVEL = frozenset(
    {
        "model",
        "messages",
        "max_tokens",
        "system",
        "temperature",
        "top_p",
        "stop_sequences",
        "stream",
        "tools",
        "tool_choice",
        "metadata",
        "output_config",
    }
)
_TRANSLATED_BLOCKS = frozenset({"text", "image", "tool_use", "tool_result"})


def _label(value: Any) -> str:
    """A field value as an error message names it: a string quoted, anything else by its type."""
    if isinstance(value, str):
        return repr(value[:80])
    return f"of JSON type {type(value).__name__}"


#: A key a refusal names as it is. Any other is the caller's text and is shown
#: escaped (``echoed_value``), so that a key cannot add a line to the message or
#: to the log that records it.
_PLAIN_KEY = re.compile(r"[A-Za-z0-9_.-]{1,64}")
#: How many refused keys a refusal names before it counts the rest.
_KEYS_NAMED = 5


def _keys(keys: list[str]) -> str:
    """Refused top-level keys as a refusal names them: plain ones as they are, others escaped."""
    named = [key if _PLAIN_KEY.fullmatch(key) else echoed_value(key) for key in keys[:_KEYS_NAMED]]
    if len(keys) > _KEYS_NAMED:
        named.append(f"and {len(keys) - _KEYS_NAMED} more")
    return ", ".join(named)


def _responses_tools_problem(tools: Any) -> str | None:
    """Why Responses ``tools`` would not be carried as written, or None.

    The translation skips anything that is not a function tool object, so
    every entry must be one.
    """
    if tools is None:
        return None
    if not isinstance(tools, list):
        return "tools: must be an array"
    for index, tool in enumerate(tools):
        if not isinstance(tool, dict):
            return f"tools.{index}: must be an object"
        kind = tool.get("type", "function")
        if kind != "function":
            return (
                f"tools.{index}: tool type {_label(kind)} is not supported in batches; "
                "only function tools are"
            )
        if "function" not in tool and not isinstance(tool.get("name"), str):
            return f"tools.{index}.name: a function tool needs a name"
    return None


class ItemRejected(Exception):
    """An item that cannot be admitted, with the error its result reports."""

    def __init__(self, code: str, message: str, *, status: int = 400, param: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.param = param


@dataclass
class AdmissionContext:
    """What admitting items needs: the caller, the route table, the services."""

    user_ctx: dict[str, Any]
    routes: Any
    services: Any
    visibility_resolver: Any
    embedding_adapters: dict[str, Any] | None
    profile: AnthropicProfile | None = None
    #: The router's embedding access gates (``FixedRouter.embedding_routes``).
    #: An embedding model with no gate here is refused, as /v1/embeddings does.
    embedding_routes: dict[str, Any] | None = None
    #: The per-route batch choices (``FixedRouter.batch_route_resolver``). A
    #: model none of whose routes batch work may use is refused, unless it is
    #: paused for a lab machine; without a resolver every route follows its
    #: locality and lab routes are off.
    batch_routes: Any = None
    #: Active ``LiveRoutingTable`` when serving from published bundles.
    live_table: Any = None
    #: Optional immutable routing snapshot for read-only batch admission.
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None
    _models: dict[tuple[str, str], str] = field(default_factory=dict)
    _views: dict[str, PublishedModelView | None] = field(default_factory=dict)

    @classmethod
    def from_services(
        cls,
        user_ctx: dict[str, Any],
        *,
        services: Any,
        router_exec: Any,
        visibility_resolver: Any,
        profile: AnthropicProfile | None = None,
    ) -> AdmissionContext:
        """Build an admission context backed by ``LiveRoutingTable`` when active."""
        active_table = resolve_active_live_routing_table(services, router_exec)
        if active_table is not None:
            return cls(
                user_ctx=user_ctx,
                routes={},
                services=services,
                visibility_resolver=visibility_resolver,
                embedding_adapters=None,
                embedding_routes=None,
                batch_routes=getattr(router_exec, "batch_route_resolver", None),
                profile=profile,
                live_table=active_table,
            )
        return cls(
            user_ctx=user_ctx,
            routes=getattr(router_exec, "routes", {}) if router_exec is not None else {},
            services=services,
            visibility_resolver=visibility_resolver,
            embedding_adapters=getattr(services, "embedding_adapters", None),
            embedding_routes=getattr(router_exec, "embedding_routes", None),
            batch_routes=getattr(router_exec, "batch_route_resolver", None),
            profile=profile,
        )


def _tools_problem(tools: Any, *, translated: bool) -> str | None:
    if tools is None:
        return None
    if not isinstance(tools, list):
        return "tools must be an array"
    for index, tool in enumerate(tools):
        if not isinstance(tool, dict):
            return f"tools.{index} must be an object"
        kind = tool.get("type")
        if kind is not None and kind != "custom":
            return (
                f"tools.{index}: tool type {_label(kind)} is not supported in batches; "
                "only client tools (name, description, input_schema) are"
            )
        if translated and ("cache_control" in tool or "strict" in tool):
            return f"tools.{index}: cache_control and strict need a native Anthropic route"
    return None


def _blocks_problem(
    content: Any, where: str, *, allowed: frozenset[str], translated: bool
) -> str | None:
    if isinstance(content, str) or content is None:
        return None
    if not isinstance(content, list):
        return f"{where}.content must be a string or an array"
    for index, block in enumerate(content):
        if not isinstance(block, dict):
            return f"{where}.content.{index} must be an object"
        kind = block.get("type")
        if not isinstance(kind, str) or kind not in allowed:
            return f"{where}.content.{index}: content block type {_label(kind)} is not supported"
        source = block.get("source")
        if isinstance(source, dict) and source.get("type") == "file":
            return f"{where}.content.{index}: Files API sources are not supported in batches"
        if translated:
            if "cache_control" in block:
                return f"{where}.content.{index}: cache_control needs a native Anthropic route"
            if block.get("citations"):
                return f"{where}.content.{index}: citations need a native Anthropic route"
            if kind == "tool_result" and isinstance(block.get("content"), list):
                for inner_index, inner in enumerate(block["content"]):
                    if not isinstance(inner, dict) or inner.get("type") != "text":
                        return (
                            f"{where}.content.{index}: a tool_result with non-text content "
                            "needs a native Anthropic route"
                        )
                    if "cache_control" in inner or inner.get("citations"):
                        return (
                            f"{where}.content.{index}.content.{inner_index}: cache_control "
                            "and citations need a native Anthropic route"
                        )
            if kind == "image" and not isinstance(source, dict):
                return f"{where}.content.{index}: image source is missing"
        elif kind == "tool_result" and isinstance(block.get("content"), list):
            nested = _blocks_problem(
                block["content"], f"{where}.content.{index}", allowed=allowed, translated=False
            )
            if nested:
                return nested
    return None


def native_messages_problem(body: dict[str, Any]) -> str | None:
    """Why *body* is outside what batch Messages items accept at all, or None.

    Every top-level key outside the accepted set is refused rather than
    ignored -- ``anthropic_version`` and ``betas`` included: the version is the
    batch's own (its ``anthropic-version`` header), and betas are not supported in batches.
    """
    unknown = sorted(set(body) - _NATIVE_TOP_LEVEL)
    if unknown:
        return f"{_keys(unknown)}: not supported in Messages batch requests"
    # A tier the passthrough would refuse is refused when the batch is created,
    # rather than when the item runs.
    tier_refused = service_tier_refusal(body.get("service_tier"))
    if tier_refused:
        return tier_refused
    if body.get("stream"):
        return "stream: must not be true in a batch"
    problem = _tools_problem(body.get("tools"), translated=False)
    if problem:
        return problem
    system = body.get("system")
    if isinstance(system, list):
        problem = _blocks_problem(system, "system", allowed=frozenset({"text"}), translated=False)
        if problem:
            return problem
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return "messages: must be a non-empty array"
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            return f"messages.{index} must be an object"
        if message.get("role") not in ("user", "assistant"):
            return f"messages.{index}.role must be 'user' or 'assistant'"
        problem = _blocks_problem(
            message.get("content"), f"messages.{index}", allowed=_NATIVE_BLOCKS, translated=False
        )
        if problem:
            return problem
    max_tokens = body.get("max_tokens")
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
        return "max_tokens: must be a positive integer"
    metadata = body.get("metadata")
    if metadata is not None and (not isinstance(metadata, dict) or set(metadata) - {"user_id"}):
        return "metadata: only user_id is accepted"
    # A route prices cache writes at the five-minute rate, and a one-hour write
    # is billed above it: refused here as the native passthrough refuses it
    # (serving.adapters.anthropic), when the batch is created rather than when
    # the item runs.
    lifetime = long_cache_lifetime(body)
    if lifetime is not None:
        path, ttl = lifetime
        return (
            f"{path}.ttl: a cache lifetime {_label(ttl)} is not supported in batches; "
            "leave ttl out for the default 5 minutes"
        )
    # So is every other cache marker the passthrough refuses: one that is not
    # an object, of a type other than ephemeral, or with another key or scope.
    return cache_marker_refusal(body)


def openai_translation_problem(body: dict[str, Any], adapter: Any = None) -> str | None:
    """Why an OpenAI-compatible adapter could not carry *body* faithfully, or None.

    A translated route must support the requested level. With thinking
    disabled it needs only the Off switch, regardless of output effort.
    """
    unknown = sorted(set(body) - _TRANSLATED_TOP_LEVEL)
    off = body.get("thinking") == {"type": "disabled"}
    if (
        unknown == ["thinking"]
        and off
        and "none" in declared_public_levels(getattr(adapter, "config", None))
    ):
        unknown = []
    if unknown:
        return f"{_keys(unknown)}: needs a native Anthropic route"
    problem = _tools_problem(body.get("tools"), translated=True)
    if problem:
        return problem
    choice = body.get("tool_choice")
    if choice is not None:
        if not isinstance(choice, dict) or choice.get("type") not in ("auto", "any", "tool"):
            return "tool_choice: only auto, any and tool are translated"
        if set(choice) - {"type", "name"}:
            return "tool_choice: disable_parallel_tool_use needs a native Anthropic route"
    system = body.get("system")
    if isinstance(system, list):
        problem = _blocks_problem(system, "system", allowed=frozenset({"text"}), translated=True)
        if problem:
            return problem
    for index, message in enumerate(body.get("messages") or []):
        if isinstance(message, dict):
            problem = _blocks_problem(
                message.get("content"),
                f"messages.{index}",
                allowed=_TRANSLATED_BLOCKS,
                translated=True,
            )
            if problem:
                return problem
    output_config = body.get("output_config")
    if output_config is not None:
        if not isinstance(output_config, dict) or set(output_config) - {"effort"}:
            return "output_config: only effort is translated; format needs a native route"
        effort = output_config.get("effort")
        if adapter is not None and effort is not None and not off:
            declared = declared_public_levels(getattr(adapter, "config", None))
            if effort not in declared:
                return f"output_config.effort {effort!r} is not supported by this model"
    return None


def adapter_problem(adapter: Any, body: dict[str, Any]) -> str | None:
    """Why *adapter* could not serve a Messages batch item faithfully, or None.

    The wire format is not enough: an OpenAI-compatible adapter whose model
    does not take tools (``supports_tools``) drops them, so an item with tools
    needs one that does.
    """
    if getattr(adapter, "native_format", None) == "openai":
        problem = openai_translation_problem(body, adapter)
        if problem:
            return problem
        config = getattr(adapter, "config", None)
        if body.get("tools") and not getattr(config, "supports_tools", True):
            return "tools: this model's route does not take tools"
    return None


@dataclass(frozen=True)
class AdapterRequirement:
    """The adapters that may serve one Messages batch item.

    Handed to the Messages execution in its ``MessagesConstraints``, which
    narrows a route's candidates through it; see
    ``serving.servers.routers.anthropic_messages._pick_dispatch_adapter``.
    """

    body: dict[str, Any]

    def problem(self, adapter: Any) -> str | None:
        """Why *adapter* cannot serve the item, or None."""
        return adapter_problem(adapter, self.body)


def _ctx_has_view_source(ctx: AdmissionContext) -> bool:
    return (
        getattr(ctx, "routing_snapshot", None) is not None
        or getattr(ctx, "live_table", None) is not None
    )


def _ctx_resolve_view(ctx: AdmissionContext, name: str) -> PublishedModelView | None:
    snapshot = getattr(ctx, "routing_snapshot", None)
    if snapshot is not None:
        return snapshot.resolve_model(name)
    live_table = getattr(ctx, "live_table", None)
    if live_table is None:
        return None
    views = getattr(ctx, "_views", None)
    if isinstance(views, dict) and name in views:
        return views[name]
    view = resolve_readonly_model_view(ctx.services, name, live_table=live_table)
    if isinstance(views, dict):
        views[name] = view
    return view


def _route_adapters(route: Any) -> list[Any]:
    if isinstance(route, PublishedModelView):
        return list(route.active_endpoints)
    return [entry[0] for entry in getattr(route, "adapters", None) or []]


def _lab_routes(ctx: AdmissionContext, canonical: str, route: Any = None) -> bool:
    """Whether *canonical*'s lab routes may take its batch work (``batch_lab_routes``)."""
    if isinstance(route, PublishedModelView):
        return route.strategy == "fixed" and not route.uses_hybrid_composition
    services = ctx.services
    return batch_lab_routes(
        getattr(services, "router", None),
        getattr(services, "model_router_registry", None),
        canonical,
    )


def _batch_adapters(
    ctx: AdmissionContext, canonical: str, route: Any, *, text: bool = False
) -> list[Any]:
    """The routes of *canonical* that may serve its batch work.

    Those batch work may use now, or while the model is paused, the lab routes
    it waits for. With *text*, of the routes that serve a text completion only:
    narrowed first, so a switched-off lab route that serves one still counts
    beside an allowed route that does not.
    """
    lab_routes = _lab_routes(ctx, canonical, route)
    adapters = _route_adapters(route)
    if text:
        adapters = [adapter for adapter in adapters if serves_text_completions(adapter)]
    return [
        adapter
        for adapter in adapters
        if route_batch_allowed(ctx.batch_routes, canonical, adapter, lab_routes=lab_routes)
    ] or [
        adapter
        for adapter in adapters
        if route_batch_paused(ctx.batch_routes, canonical, adapter, lab_routes=lab_routes)
    ]


async def _admit_route_model(
    model: Any,
    ctx: AdmissionContext,
    *,
    alias_resolver: Callable[[str], str] | None = None,
) -> tuple[str, Any]:
    """Return ``(canonical id, route)`` of a chat-route model the caller may batch."""
    if not isinstance(model, str) or not model:
        raise ItemRejected("invalid_request", "model: a model name is required", param="model")
    use_view = _ctx_has_view_source(ctx)
    if is_auto_model_id(model):
        registered_as_chat = (
            (
                (auto_view := _ctx_resolve_view(ctx, model)) is not None
                and auto_view.model_type != "embedding"
            )
            if use_view
            else (model in ctx.routes)
        )
        if not registered_as_chat or await auto_mode_for(model, ctx.services) is not None:
            raise ItemRejected(
                "invalid_request",
                f"auto models ({AUTO_MODEL_ID!r}, '{AUTO_MODEL_PREFIX}<tier>') cannot be used in a "
                "batch; name a specific model",
                param="model",
            )
    lookup = alias_resolver(model) if alias_resolver is not None else model
    if use_view:
        view = _ctx_resolve_view(ctx, lookup)
        if (
            view is None
            or view.model_type == "embedding"
            or not view.active_endpoints
            or (
                await model_view_access_denial(
                    view, ctx.user_ctx, visibility_resolver=ctx.visibility_resolver
                )
                is not None
            )
        ):
            raise ItemRejected(
                "model_not_found",
                model_not_found_detail(model, user_ctx=ctx.user_ctx),
                status=404,
                param="model",
            )
        canonical = view.model_id
        route: Any = view
    else:
        route = ctx.routes.get(lookup)
        if (
            route is None
            or not _route_adapters(route)
            or (
                await model_access_denial(
                    route, lookup, ctx.user_ctx, visibility_resolver=ctx.visibility_resolver
                )
                is not None
            )
        ):
            # Every reason the caller may not use a model reads as an unknown model,
            # as on the interactive surfaces.
            raise ItemRejected(
                "model_not_found",
                model_not_found_detail(model, user_ctx=ctx.user_ctx),
                status=404,
                param="model",
            )
        canonical = route_canonical_model_id(route, lookup)
    adapters = _route_adapters(route)
    lab_routes = _lab_routes(ctx, canonical, route)
    if not any_batch_route(
        ctx.batch_routes, canonical, adapters, lab_routes=lab_routes
    ) and not routes_paused(ctx.batch_routes, canonical, adapters, lab_routes=lab_routes):
        # Refused now rather than queued to wait for a route that never comes;
        # an item already queued fails with the same reason (scheduler). A
        # model whose only batch routes are lab routes switched off is accepted:
        # its items wait for a machine to be switched back on.
        raise ItemRejected(
            BATCH_ROUTE_UNAVAILABLE, batch_route_refusal(model), status=400, param="model"
        )
    return canonical, route


def check_pacer() -> Pacer:
    """Return the pacer of a loop that checks a batch's requests, one step for each.

    A check costs what its request holds, so the event loop gets a turn by the
    bytes checked, not by the number of requests: 128 KiB take 3 to 30 ms, the
    longer the more messages are in them. A request counts 1 KiB more than it
    holds, for the part of a check that is the same for every request.
    """
    return Pacer(128 * 1024, each=1024)


@dataclass(frozen=True)
class ItemProblem:
    """Why an item was refused, as a value: the stored error and the caller's message."""

    code: str
    message: str
    status: int
    param: str | None


async def check_item(
    target: str, body: Any, ctx: AdmissionContext
) -> tuple[str | None, ItemProblem | None]:
    """:func:`admit_item` as a value: ``(canonical model, None)`` or ``(None, problem)``."""
    try:
        return await admit_item(target, body, ctx), None
    except ItemRejected as rejected:
        return None, ItemProblem(rejected.code, rejected.message, rejected.status, rejected.param)


async def admit_item(target: str, body: Any, ctx: AdmissionContext) -> str:
    """Check an item's body for *target*; return the canonical model it runs on.

    Raises:
        ItemRejected: The item cannot run as written.
    """
    try:
        return await _admit_body(target, body, ctx)
    except RecursionError:
        # A backstop: every entry point parses a body with a depth limit
        # (``admission.MAX_JSON_DEPTH``) well inside the interpreter's, so a
        # check that still recursed out may be a bug of ours. Logged for that,
        # and the item refused rather than raised to the validator, which
        # would try the batch again forever.
        logger.warning("batch item admission exceeded the recursion limit", exc_info=True)
        raise ItemRejected("invalid_request", "body is nested too deeply", param="body") from None


async def _admit_body(target: str, body: Any, ctx: AdmissionContext) -> str:
    if not isinstance(body, dict):
        raise ItemRejected("invalid_request", "body must be a JSON object")
    check_limits = {
        TARGET_CHAT: chat_limit_problem,
        TARGET_MESSAGES: messages_limit_problem,
        TARGET_RESPONSES: responses_limit_problem,
    }.get(target)
    if check_limits is not None:
        if (problem := check_limits(body)) is not None:
            raise ItemRejected("invalid_request", problem)
        # Each of these endpoints asks this too, before it picks a route. It names
        # its surfaces as the targets are named.
        intent = _batch_intent(body, target)
        if target == TARGET_CHAT:
            return await _admit_chat(body, ctx, intent)
        if target == TARGET_MESSAGES:
            return await _admit_messages(body, ctx, intent)
        return await _admit_responses(body, ctx, intent)
    if target == TARGET_COMPLETIONS:
        return await _admit_completions(body, ctx)
    if target == TARGET_EMBEDDINGS:
        return await _admit_embeddings(body, ctx)
    raise ItemRejected("invalid_request", f"unsupported batch target {target!r}")


async def _cached_route_model(
    model: Any, ctx: AdmissionContext, target: str, resolver: Callable[[str], str] | None = None
) -> tuple[str, Any]:
    key = (target, model if isinstance(model, str) else repr(model))
    canonical = ctx._models.get(key)
    if canonical is not None:
        lookup = resolver(model) if resolver else model
        route = (
            _ctx_resolve_view(ctx, lookup) if _ctx_has_view_source(ctx) else ctx.routes.get(lookup)
        )
        return canonical, route
    canonical, route = await _admit_route_model(model, ctx, alias_resolver=resolver)
    if target != TARGET_COMPLETIONS and completion_model(route):
        # No chat template: every item would reach an engine that can only
        # answer 400. Refused as the online surface refuses it, naming the
        # target's endpoint as OpenAI does (no leading slash).
        raise ItemRejected(
            "invalid_request", chat_refusal(TARGET_PATHS[target].lstrip("/")), param="model"
        )
    ctx._models[key] = canonical
    return canonical, route


def _batch_intent(body: dict[str, Any], target: str) -> ReasoningIntent:
    try:
        return parse_reasoning(body, target)
    except InvalidReasoning as exc:
        raise ItemRejected("invalid_request", str(exc)) from None


def _reasoning_adapters(route, allowed, intent: ReasoningIntent, modalities):
    """Check each item, including a cache hit, against the intersection at enqueue time."""
    policy = policy_for(route)
    if policy is None:
        return allowed
    try:
        resolved = policy.resolve(intent)
        if resolved is None:
            return allowed
        scope = policy.scope(
            resolved,
            route,
            modalities=modalities,
            existing=frozenset(endpoint_id_for_adapter(a) for a in allowed),
            batch=True,
        )
    except ReasoningRefusal as exc:
        raise ItemRejected(exc.code, str(exc), status=exc.status) from exc
    return [a for a in allowed if endpoint_id_for_adapter(a) in scope]


async def _admit_chat(body: dict[str, Any], ctx: AdmissionContext, intent: ReasoningIntent) -> str:
    try:
        chat = ChatCompletionRequest.model_validate(body)
    except ValidationError as exc:
        raise ItemRejected(
            "invalid_request",
            f"body is not a valid chat completion request: {summarize_validation_error(exc, body)}",
        ) from None
    if chat.stream:
        raise ItemRejected("invalid_request", "stream must not be true in a batch", param="stream")
    canonical, route = await _cached_route_model(chat.model, ctx, TARGET_CHAT)
    allowed = _reasoning_adapters(
        route,
        _batch_adapters(ctx, canonical, route),
        intent,
        required_modalities(body["messages"]),
    )
    if chat.logprob_token_ids:
        # Refused now, as the item would be when it runs (execute_chat), rather
        # than once its batch has started.
        refusal = logprob_token_ids_refusal(chat.model, allowed)
        if refusal is not None:
            raise ItemRejected("invalid_request", refusal, param=LOGPROB_TOKEN_IDS)
    return canonical


async def _admit_completions(body: dict[str, Any], ctx: AdmissionContext) -> str:
    """Admit a text completion: as ``/v1/completions`` serves it, on a route that serves one.

    The body is read as the online route reads it (``chat_request``), and the
    chat body it maps to validated as the execution will validate it, so a bad
    value refuses the whole batch before any of its requests runs.
    """
    try:
        chat_body, _text = chat_request(body)
    except TextCompletionRequestError as exc:
        raise ItemRejected("invalid_request", exc.message) from None
    if chat_body.get("stream"):
        raise ItemRejected("invalid_request", "stream must not be true in a batch", param="stream")
    if problem := chat_limit_problem(chat_body):
        raise ItemRejected("invalid_request", problem)
    try:
        chat = ChatCompletionRequest.model_validate(chat_body)
    except ValidationError as exc:
        raise ItemRejected(
            "invalid_request",
            "body is not a valid text completion request: "
            f"{summarize_validation_error(exc, chat_body)}",
        ) from None
    canonical, route = await _cached_route_model(chat.model, ctx, TARGET_COMPLETIONS)
    serving = _batch_adapters(ctx, canonical, route, text=True)
    if not serving:
        # Refused now, as the item would be when it runs (execute_chat): no
        # route batch work may use sends a prompt to an engine untemplated.
        raise ItemRejected(
            BATCH_ROUTE_UNAVAILABLE,
            text_completion_refusal(chat.model, chat=not completion_model(route)),
            status=400,
            param="model",
        )
    if chat.logprob_token_ids:
        refusal = logprob_token_ids_refusal(chat.model, serving)
        if refusal is not None:
            raise ItemRejected("invalid_request", refusal, param=LOGPROB_TOKEN_IDS)
    return canonical


async def _admit_embeddings(body: dict[str, Any], ctx: AdmissionContext) -> str:
    try:
        request = EmbeddingRequest.model_validate(body)
    except ValidationError as exc:
        raise ItemRejected(
            "invalid_request",
            f"body is not a valid embeddings request: {summarize_validation_error(exc, body)}",
        ) from None
    return await _admit_embedding_model(request.model, ctx)


async def _admit_embedding_model(model: str, ctx: AdmissionContext) -> str:
    """The canonical id of an embedding model the caller may batch."""
    if _ctx_has_view_source(ctx):
        view = _ctx_resolve_view(ctx, model)
        if (
            view is None
            or view.model_type != "embedding"
            or not view.has_embedding_adapter
            or (
                await model_view_access_denial(
                    view, ctx.user_ctx, visibility_resolver=ctx.visibility_resolver
                )
                is not None
            )
        ):
            raise ItemRejected(
                "model_not_found",
                model_not_found_detail(model, user_ctx=ctx.user_ctx, noun="Embedding model"),
                status=404,
                param="model",
            )
        if not any_batch_route(ctx.batch_routes, view.model_id, view.active_endpoints):
            raise ItemRejected(
                BATCH_ROUTE_UNAVAILABLE, batch_route_refusal(model), status=400, param="model"
            )
        primary_cfg = view.primary_embedding_config
        return getattr(primary_cfg, "id", None) or view.model_id
    adapters = ctx.embedding_adapters or {}
    adapter = adapters.get(model)
    gate = (ctx.embedding_routes or {}).get(model)
    if (
        adapter is None
        # The gate is mandatory, as on /v1/embeddings: an adapter without one
        # is refused, never admitted ungated.
        or gate is None
        or (
            await model_access_denial(
                gate, model, ctx.user_ctx, visibility_resolver=ctx.visibility_resolver
            )
            is not None
        )
    ):
        # Every reason reads as an unknown model, as on the interactive surface.
        raise ItemRejected(
            "model_not_found",
            model_not_found_detail(model, user_ctx=ctx.user_ctx, noun="Embedding model"),
            status=404,
            param="model",
        )
    if not any_batch_route(ctx.batch_routes, model, embedding_backends(adapter)):
        raise ItemRejected(
            BATCH_ROUTE_UNAVAILABLE, batch_route_refusal(model), status=400, param="model"
        )
    # The embedding adapter is looked up by the name as given, as the
    # interactive endpoint does; its configured id is what the cap keys on.
    return getattr(getattr(adapter, "config", None), "id", None) or model


async def resolve_model(target: str, model: Any, ctx: AdmissionContext) -> str:
    """The canonical model a ``chat`` or ``embeddings`` item naming *model* would run on.

    The model checks of :func:`admit_item` alone, with the same refusals --
    auto models, and every reason the caller may not use a model reading as
    an unknown one -- for a caller that checks the rest of the body itself.

    Raises:
        ItemRejected: The caller may not batch *model* for *target*.
    """
    if target == TARGET_CHAT:
        canonical, _route = await _cached_route_model(model, ctx, TARGET_CHAT)
        return canonical
    if target == TARGET_EMBEDDINGS:
        if not isinstance(model, str) or not model:
            raise ItemRejected("invalid_request", "model: a model name is required", param="model")
        return await _admit_embedding_model(model, ctx)
    raise ItemRejected("invalid_request", f"unsupported batch target {target!r}")


async def _admit_messages(
    body: dict[str, Any], ctx: AdmissionContext, intent: ReasoningIntent
) -> str:
    for required in ("model", "messages", "max_tokens"):
        if required not in body:
            raise ItemRejected("invalid_request", f"{required}: Field required", param=required)
    problem = native_messages_problem(body)
    if problem:
        raise ItemRejected("invalid_request", problem)
    if ctx.profile is None:
        # The batch's anthropic-version decides the rules below; without one a
        # request would be admitted under none of them.
        raise ItemRejected("invalid_request", "anthropic-version: a Messages batch needs one")
    violation = profile_violation(ctx.profile, body)
    if violation:
        raise ItemRejected("invalid_request", violation)
    canonical, route = await _cached_route_model(
        body["model"], ctx, TARGET_MESSAGES, resolve_anthropic_alias
    )
    allowed = _batch_adapters(ctx, canonical, route)
    if not allowed:
        raise ItemRejected(
            BATCH_ROUTE_UNAVAILABLE, batch_route_refusal(body["model"]), status=400, param="model"
        )
    allowed = _reasoning_adapters(route, allowed, intent, message_modalities(body))
    problems = [adapter_problem(adapter, body) for adapter in allowed]
    if all(problems):
        raise ItemRejected(
            "invalid_request",
            f"model {body['model']!r} cannot serve this request as written: {problems[0]}",
        )
    return canonical


#: Responses parameters a batch item may carry (anything else is refused).
_RESPONSES_KEYS = frozenset(
    {
        "model",
        "input",
        "instructions",
        "max_output_tokens",
        "temperature",
        "top_p",
        "stop",
        "seed",
        "frequency_penalty",
        "presence_penalty",
        "reasoning",
        "text",
        "tools",
        "tool_choice",
        "metadata",
        "store",
        "stream",
        "background",
        "parallel_tool_calls",
        "user",
    }
)


#: Responses input item types the translation carries (anything else is dropped there).
_RESPONSES_ITEMS = frozenset({None, "message", "function_call", "function_call_output"})
#: Content part types the translation carries.
_RESPONSES_PARTS = frozenset(
    {"input_text", "output_text", "text", "summary_text", "input_image", "image_url", "image"}
)


def _responses_input_problem(value: Any) -> str | None:
    """Why a Responses ``input`` holds something the translation would drop, or None."""
    if value is None or isinstance(value, str):
        return None
    if not isinstance(value, list):
        return "input: must be a string or an array of input items"
    for index, item in enumerate(value):
        if isinstance(item, str):
            continue
        if not isinstance(item, dict):
            return f"input.{index}: must be an object"
        kind = item.get("type")
        if (kind is not None and not isinstance(kind, str)) or kind not in _RESPONSES_ITEMS:
            return f"input.{index}: input item type {_label(kind)} is not supported in batches"
        content = item.get("content")
        if kind in (None, "message") and isinstance(content, list):
            for part_index, part in enumerate(content):
                if isinstance(part, str):
                    continue
                if not isinstance(part, dict):
                    return f"input.{index}.content.{part_index}: must be an object"
                part_type = part.get("type")
                if not isinstance(part_type, str) or part_type not in _RESPONSES_PARTS:
                    return (
                        f"input.{index}.content.{part_index}: content type {_label(part_type)} "
                        "is not supported in batches"
                    )
                if part_type in ("input_image", "image_url", "image") and not isinstance(
                    part.get("image_url"), (str, dict)
                ):
                    return (
                        f"input.{index}.content.{part_index}: images must be given by image_url "
                        "(file references are not supported in batches)"
                    )
        elif kind in (None, "message") and content is not None and not isinstance(content, str):
            return f"input.{index}.content: must be a string or an array"
        if kind == "function_call_output" and not isinstance(item.get("output"), str):
            # An object would be sent as its JSON text and a file part dropped
            # (serving.protocols.responses_translator); only text is carried as written.
            return f"input.{index}.output: only text tool outputs are supported in batches"
    return None


async def _admit_responses(
    body: dict[str, Any], ctx: AdmissionContext, intent: ReasoningIntent | None = None
) -> str:
    for refused in ("previous_response_id", "conversation"):
        if body.get(refused) is not None:
            raise ItemRejected(
                "invalid_request",
                f"{refused}: batch Responses requests are independent; chaining is not supported",
                param=refused,
            )
    unknown = sorted(set(body) - _RESPONSES_KEYS)
    if unknown:
        raise ItemRejected(
            "invalid_request", f"{_keys(unknown)}: not supported in batch Responses requests"
        )
    if body.get("store") is True:
        raise ItemRejected(
            "invalid_request",
            "store: batch Responses requests are not stored; omit store or set it to false",
            param="store",
        )
    if body.get("stream"):
        raise ItemRejected("invalid_request", "stream must not be true in a batch", param="stream")
    if body.get("background"):
        raise ItemRejected(
            "invalid_request", "background is not supported in a batch", param="background"
        )
    if body.get("parallel_tool_calls") is False:
        raise ItemRejected(
            "invalid_request",
            "parallel_tool_calls: false is not supported in batch Responses requests",
            param="parallel_tool_calls",
        )
    # Refused as the request would be when it runs; a batch takes no
    # truncation at all (_RESPONSES_KEYS), so only metadata can fail here.
    if problem := echo_problem(body):
        raise ItemRejected("invalid_request", problem, param="metadata")
    if "input" not in body:
        raise ItemRejected("invalid_request", "input: Field required", param="input")
    problem = _responses_input_problem(body.get("input"))
    if problem:
        raise ItemRejected("invalid_request", problem, param="input")
    text = body.get("text")
    if text is not None:
        fmt = text.get("format") if isinstance(text, dict) else None
        if (
            not isinstance(text, dict)
            or set(text) - {"format"}
            or (fmt is not None and not isinstance(fmt, dict))
            or (
                isinstance(fmt, dict)
                and fmt.get("type") not in ("text", "json_object", "json_schema")
            )
        ):
            raise ItemRejected(
                "invalid_request",
                "text: only format (text, json_object or json_schema) is supported in batches",
                param="text",
            )
    reasoning = body.get("reasoning")
    if reasoning is not None and (not isinstance(reasoning, dict) or set(reasoning) - {"effort"}):
        raise ItemRejected(
            "invalid_request", "reasoning: only effort is supported", param="reasoning"
        )
    problem = _responses_tools_problem(body.get("tools"))
    if problem:
        raise ItemRejected("invalid_request", problem, param="tools")
    params, dropped = responses_request_to_chat_params(body)
    if dropped:
        raise ItemRejected(
            "invalid_request",
            f"tools: hosted tool types {sorted(set(dropped))} are not supported in batches",
            param="tools",
        )
    # Execution translates to Chat before validating its fields. Apply the
    # same validation now, so a bad range or type refuses the entire batch
    # before any of its other requests can run.
    messages = responses_input_to_messages(body.get("input"))
    if body.get("instructions"):
        messages.insert(0, {"role": "system", "content": body["instructions"]})
    chat_body = {
        "model": body.get("model"),
        "messages": merge_leading_system_messages(messages),
        **params,
    }
    if problem := chat_limit_problem(chat_body):
        raise ItemRejected("invalid_request", problem)
    try:
        ChatCompletionRequest.model_validate(chat_body)
    except ValidationError as exc:
        raise ItemRejected(
            "invalid_request",
            f"body is not a valid Responses request: {summarize_validation_error(exc, chat_body)}",
        ) from None
    canonical, route = await _cached_route_model(body.get("model"), ctx, TARGET_RESPONSES)
    _reasoning_adapters(
        route,
        _batch_adapters(ctx, canonical, route),
        intent or _batch_intent(body, TARGET_RESPONSES),
        required_modalities(chat_body["messages"]),
    )
    return canonical
