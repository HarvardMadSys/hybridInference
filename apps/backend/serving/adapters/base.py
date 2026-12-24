"""Base adapter interface and shared utilities for LLM providers."""

import functools
import json
import time
import traceback
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any, Literal, ParamSpec, TypeVar, cast
from urllib.parse import urlsplit

from serving.http import AsyncHTTPClient
from serving.pricing import PricingSchedule
from serving.stream import StreamChunk, make_stream_chunk
from serving.utils.logging import get_logger

logger = get_logger(__name__)

_P = ParamSpec("_P")
_R = TypeVar("_R")


def converts_client_body(convert: Callable[_P, _R]) -> Callable[_P, _R]:
    """Answer a chat body that *convert* cannot read as the caller's 400.

    For a pure function that only rewrites the client's messages, tools or
    ``tool_choice`` for an upstream: an error it raises is about that body, not
    about the endpoint. Raised as it was, three such requests opened the
    endpoint's circuit for every caller with nothing sent upstream. The error
    becomes an ``UntranslatableRequest``, as on ``/v1/messages``. Never put it
    on code that reads an upstream's response, whose errors are the endpoint's.

    A bug in the conversion surfaces the same way, so each is logged with the
    error's type and where it was raised, and nothing of the body.
    """

    @functools.wraps(convert)
    def converted(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return convert(*args, **kwargs)
        except (AttributeError, LookupError, TypeError, ValueError, RecursionError) as exc:
            from serving.adapters.anthropic_translator import UntranslatableRequest

            raised_at = traceback.extract_tb(exc.__traceback__)[-1]
            logger.warning(
                "untranslatable_request",
                extra={
                    "event": "untranslatable_request",
                    "source": f"{convert.__name__}, raised in {raised_at.name}:{raised_at.lineno}",
                    "error_type": type(exc).__name__,
                },
            )
            raise UntranslatableRequest(
                "Invalid request: a message, tool or tool_choice has an unsupported shape"
            ) from exc

    return converted


ExplicitDeploymentType = Literal["self_hosted", "provider_api"]
DeploymentType = Literal["auto", "self_hosted", "provider_api"]


def validate_deployment_type(value: object) -> DeploymentType:
    """Validate an endpoint's deployment classification without coercion."""
    if not isinstance(value, str) or value not in ("auto", "self_hosted", "provider_api"):
        raise ValueError("deployment_type must be one of: auto, self_hosted, provider_api")
    return cast("DeploymentType", value)


def validate_persisted_deployment_type(value: object) -> ExplicitDeploymentType:
    """Validate a persisted route deployment classification without allowing ``auto``."""
    if not isinstance(value, str) or value not in ("self_hosted", "provider_api"):
        raise ValueError("deployment_type must be one of: self_hosted, provider_api")
    return cast("ExplicitDeploymentType", value)


Admission = Literal["nimbus"]


def validate_admission(value: object) -> Admission | None:
    """Validate which admission process answers at an endpoint, without coercion."""
    if value is None:
        return None
    if value != "nimbus":
        raise ValueError('admission must be "nimbus" when given')
    return "nimbus"


def validate_admission_lease_socket(value: object, admission: object) -> None:
    """Require a usable Unix path exactly when the route needs a Nimbus lease."""
    if admission is None:
        if value is not None:
            raise ValueError('admission_lease_socket requires admission: "nimbus"')
        return
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.rsplit("/", 1)[-1] in {"", ".", ".."}
        or "://" in value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError(
            'admission: "nimbus" requires an absolute Unix socket path in admission_lease_socket'
        )


@dataclass
class UsageInfo:
    """Token usage statistics with cache and reasoning token support."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    reasoning_tokens: int = 0
    # Cache tokens for cost calculation
    cache_read_tokens: int = 0  # Tokens read from cache (cheaper)
    cache_write_tokens: int = 0  # Tokens written to cache (may have cost)
    # True when the provider explicitly reported a cache-read count (even 0), so
    # to_dict() can distinguish a reported miss (0) from "not reported" (absent).
    cache_read_reported: bool = False
    # True when the provider explicitly reported a reasoning count (even 0), so
    # to_dict() can tell a model that did not reason (0) from "not reported".
    reasoning_reported: bool = False
    # OpenRouter-reported per-request upstream cost in USD. Internal-only:
    # NOT serialized via to_dict() to avoid leaking to API clients. Logged
    # to api_logs.upstream_cost_usd for ops/billing reconciliation.
    upstream_cost_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert usage info to OpenAI-compatible dict format."""
        result: dict[str, Any] = {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }
        # Include reasoning tokens if present (for models like DeepSeek-R1),
        # including a reported 0, which api_logs stores as 0 rather than NULL.
        if self.reasoning_reported or self.reasoning_tokens > 0:
            result["reasoning_tokens"] = self.reasoning_tokens
        # Include cache tokens. Emit cache_read even when the provider reported
        # an explicit 0 (cache_read_reported) so downstream logging and billing
        # can distinguish a reported miss (0) from "not reported" (absent).
        if self.cache_read_reported or self.cache_read_tokens > 0:
            result["cache_read_tokens"] = self.cache_read_tokens
            result["cached_tokens"] = self.cache_read_tokens
            # Also surface the OpenAI-standard nested shape so SDK clients that
            # read usage.prompt_tokens_details.cached_tokens see the cache hit.
            result["prompt_tokens_details"] = {"cached_tokens": self.cache_read_tokens}
        if self.cache_write_tokens > 0:
            result["cache_write_tokens"] = self.cache_write_tokens
        return result


@dataclass
class ModelConfig:
    """Configuration for a model and its upstream provider."""

    id: str
    name: str
    provider: str
    base_url: str
    api_key: str | None = None
    # Optional list of API keys for multi-key rotation. When set, takes
    # precedence over ``api_key`` and the adapter constructs a KeyPool.
    # Only one of ``api_key`` / ``api_keys`` should be set per route.
    #
    # RouteWise treats one route entry as one endpoint candidate. Therefore,
    # ``api_keys`` means "this endpoint is an aggregate key pool": latency,
    # failures, and quota accounting are learned for the pool as a whole. If
    # individual keys represent separate scarce resources, configure them as
    # separate route entries with distinct endpoint_id values instead.
    api_keys: list[str] | None = None
    # Model type: "chat" for LLMs, "completion" for LLMs with no chat template
    # (base models: /v1/completions only), "embedding" for embedding models.
    model_type: str = "chat"
    # Public aliases that should also route to this adapter configuration.
    aliases: list[str] = field(default_factory=list)
    # Provider-specific model identifier to send to upstream. If not set,
    # `id` is used.
    provider_model_id: str | None = None
    # Unique endpoint identifier for availability tracking and circuit breaker.
    # Format: "{provider}:{host}:{port}" or "{provider}:{host}".
    # If not set, falls back to `provider`.
    endpoint_id: str | None = None
    quantization: str = "bf16"
    input_modalities: list[str] = field(default_factory=lambda: ["text"])
    output_modalities: list[str] = field(default_factory=lambda: ["text"])
    context_length: int = 8192
    max_output_length: int = 4096
    # Whether this route's ``context_length`` and ``max_output_length`` were
    # stated -- by its model's catalog entry, by the admin who created the route,
    # or by an admin's capability override -- rather than left at the defaults
    # above, which are no fact about any upstream. Only a declared output limit
    # is sent upstream for a request that names none
    # (``OpenAICompatAdapter._apply_default_output_limit``).
    token_limits_declared: bool = False
    supports_tools: bool = False
    supports_structured_output: bool = False
    # The endpoint is a vLLM server, which takes ``structured_outputs`` beside
    # ``response_format``. Set by the registry for ``kind: vllm`` routes.
    vllm_structured_outputs: bool = False
    # Lazily loaded on shared GPUs (ops/local_deployment_proxy): started by the
    # first request, stopped when idle, and refused fast when no GPU is vacant.
    # Exposed through /v1/models so synthetic monitors can skip these models —
    # a periodic probe is exactly the traffic that defeats on-demand serving:
    # it pins whichever backends win the GPU race and reports the rest as
    # outages on capacity the probe itself is consuming.
    on_demand: bool = False
    supported_params: list[str] = field(
        default_factory=lambda: ["temperature", "top_p", "max_tokens"]
    )
    # The values this model's ``reasoning_effort`` actually accepts. Meaningful
    # only when ``reasoning_effort`` is in ``supported_params``; empty otherwise.
    #
    # **Absent means "not offered", never a guessed default.** The obvious
    # default -- low/medium/high -- is wrong for the model that most wants this
    # knob: glm-5.3 takes low/high/max and has no medium. A default would hand
    # every consumer a value the upstream 400s on, which is the failure this
    # field exists to prevent. A deployment that wants the knob declares the
    # domain it verified.
    reasoning_efforts: list[str] = field(default_factory=list)
    # Route-level, strict public -> upstream translation of ``reasoning_effort``
    # (``serving.adapters.reasoning_effort``). Empty: the legacy contract above.
    # Set: its keys are the only public levels this route takes, each sent
    # upstream as its value, whatever ``supported_params`` / ``reasoning_efforts``
    # say. Only adapters that forward the parameter may carry one.
    reasoning_effort_map: dict[str, str] = field(default_factory=dict)
    # Derived when the adapter is built. Never written into catalog documents
    # or capability overrides, and recomputed whenever the target changes.
    reasoning_effort_preset_label: str | None = None
    reasoning_effort_preset_map: dict[str, str] = field(default_factory=dict)
    reasoning_effort_declared: bool = True
    pricing: dict[str, str] = field(
        default_factory=lambda: {
            "prompt": "0",
            "completion": "0",
            "image": "0",
            "request": "0",
            "input_cache_reads": "0",
            "input_cache_writes": "0",
        }
    )
    pricing_schedule: PricingSchedule | dict[str, Any] | None = None
    pricing_source: dict[str, str] | None = None
    pricing_currency: Literal["USD", "CNY"] = "USD"
    # Output processor override for OpenAICompatAdapter.
    # When set, bypasses auto-detection based on model ID.
    # Values: "default", "glm", "qwen_coder", "think_block",
    # "reasoning_extract".
    processor: str | None = None
    # Auth/header overrides for OpenAICompatAdapter-like providers.
    use_bearer_auth: bool = True
    auth_header_name: str | None = None
    auth_format: str | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)
    extra_query: dict[str, str] = field(default_factory=dict)
    # Default fields merged into OpenAI-compatible upstream request bodies.
    # Core fields and validated client parameters take precedence.
    extra_body: dict[str, Any] = field(default_factory=dict)
    # Optional upstream chat endpoint path override for OpenAI-like providers
    # that do not expose the default /v1/chat/completions route.
    chat_path: str | None = None
    # Optional embeddings path appended to base_url instead of inferring /v1.
    # Route-specific because endpoints can use different API version prefixes.
    embeddings_path: str | None = None
    # Whether this endpoint runs an sglang server started with
    # --enable-priority-scheduling. When set, the OpenAI-compatible adapter
    # stamps the router's per-request priority onto the upstream body so a
    # mega-prefill is scheduled behind interactive traffic instead of ahead of
    # it. Opt-in per route because the value carries sglang's convention
    # (higher integer first): vLLM's priority policy reads the opposite way, and
    # a remote provider has no reason to accept the field at all.
    priority_scheduling: bool = False
    # Nimbus routes point at SGLang and acquire a lease over this socket
    # before each generation. Neither field is inherited by cloud routes.
    admission: Admission | None = None
    admission_lease_socket: str | None = None
    # Whether this engine can enforce a JSON response_format on a leased chat.
    admission_json_formats: bool = False
    # Whether a ``*_tokens_details`` key that arrives null from this endpoint
    # means "measured, nothing cached" (0) rather than "this server does not
    # report cache usage" (None). The two are identical on the wire: sglang with
    # --enable-cache-report answers a prefix-cache miss with
    # `"prompt_tokens_details": null`, while sglang without the flag -- and vLLM
    # without --enable-prompt-tokens-details -- send that same null on every
    # request, hit or miss. Only the route's own configuration settles which one
    # this endpoint is, so it is opt-in per route and defaults to off: turning it
    # on for a server that does not report replaces an honest NULL with a
    # fabricated measured miss, which is the harder error to notice later. The
    # loader accepts it only on a route (never inherited from the model) and only
    # as a real boolean; see servers/registry.py.
    null_cache_details_means_miss: bool = False
    # Provider profile for usage extraction (e.g. "deepseek" for cache hit/miss semantics).
    # When set, OpenAICompatAdapter uses profile-specific usage normalization.
    provider_profile: str | None = None
    # Generic per-route metadata consumed by routing strategies. RouteWise
    # mirrors `provider_type` here during config loading.
    route_metadata: dict[str, Any] = field(default_factory=dict)
    # Deployment ownership, independent of adapter protocol and RouteWise category.
    # Auto preserves hostname detection in Python tests; persisted routes are explicit.
    deployment_type: DeploymentType = "auto"
    # True when a catalog route omitted deployment_type and boot inferred it from
    # the host; remote-media SSRF checks still apply conservative heuristics for
    # non-public or engine routes unless provider_api was explicitly declared.
    deployment_type_inferred: bool = False
    # RouteWise provider category for this endpoint.
    provider_type: str = "on_demand"
    # RouteWise route-level metadata. These fields are not sent upstream; they
    # are carried from models.yaml to the RouteWise candidate extractor.
    routewise_pool: str | None = None
    quota_pool: str | None = None
    concurrency_pool: str | None = None
    quota_source: dict[str, Any] | None = None
    quota: dict[str, Any] | None = None
    concurrency: dict[str, Any] | None = None
    # Whether to send `stream_options: {"include_usage": True}` on streaming requests.
    # Enable for upstreams that support it (local vLLM/SGLang and most
    # OpenAI-compatible providers; see servers/registry.py _make_adapter for the
    # enabled set). Leave False for providers that strictly validate the request
    # body and reject unknown fields (e.g. some Ollama/Chutes/Featherless
    # deployments). A route may set `include_usage_in_stream:` in models.yaml to
    # override the kind default in either direction; see the registry loader.
    include_usage_in_stream: bool = False
    # The upstream reasons without being asked and streams none of it as text,
    # so the OpenAI-compatible adapter treats every request as asking for
    # reasoning unless the body turns it off (``openai_compat.asks_for_reasoning``):
    # an answer with no reasoning text before it then reports hidden reasoning,
    # and a stream cut off before its usage is billed a floor for it
    # (``dispatch_watch.DispatchRecord.output_floor``). Route-level only, like
    # ``include_usage_in_stream``: it states how one endpoint answers.
    hides_reasoning: bool = False
    # When set, OpenRouterAdapter pins requests to this OpenRouter upstream
    # provider via `provider.order=[<slug>]` and `allow_fallbacks=false`.
    # Set automatically by parse_openrouter_kind() when the YAML uses
    # `kind: openrouter[<slug>]`. None for bare `kind: openrouter`.
    openrouter_pinned_provider: str | None = None
    # Optional OpenRouter provider sorting policy for bare OpenRouter routes.
    # Values accepted by OpenRouter: "price", "throughput", or "latency".
    openrouter_sort: str | None = None

    def __post_init__(self) -> None:
        """Normalize never-None collection fields seeded with an explicit None.

        Config-merge layers (e.g. registry top_cfg inheritance) can pass an
        explicit ``None`` for a dict field. ``@dataclass`` ``default_factory``
        only fires when the argument is *omitted*, so the ``None`` is stored
        verbatim and later crashes spread-unpacks like ``{**extra_body}`` with
        ``TypeError: 'NoneType' object is not a mapping``. Coerce the dict-typed
        request/transport fields back to ``{}`` here as a last line of defense.
        """
        self.deployment_type = validate_deployment_type(self.deployment_type)
        self.admission = validate_admission(self.admission)
        validate_admission_lease_socket(self.admission_lease_socket, self.admission)
        if self.admission == "nimbus" and (
            self.deployment_type != "self_hosted" or self.model_type != "chat"
        ):
            raise ValueError("Nimbus admission requires a self_hosted chat route")
        if self.pricing_currency not in ("USD", "CNY"):
            raise ValueError("pricing_currency must be USD or CNY")
        for _name in ("extra_body", "extra_headers", "extra_query", "route_metadata"):
            if getattr(self, _name) is None:
                setattr(self, _name, {})
        if isinstance(self.pricing_schedule, dict):
            self.pricing_schedule = PricingSchedule.from_raw(self.pricing_schedule)
        elif self.pricing_schedule is not None and not isinstance(
            self.pricing_schedule, PricingSchedule
        ):
            raise ValueError("pricing_schedule must be a mapping or PricingSchedule")
        if self.pricing_source is not None:
            source = self.pricing_source
            if (
                not isinstance(source, dict)
                or set(source) != {"provider", "model"}
                or source.get("provider") != "deepseek"
                or source.get("model") not in ("deepseek-flash", "deepseek-v4-pro")
            ):
                raise ValueError(
                    "pricing_source must name provider=deepseek and model=deepseek-flash "
                    "or deepseek-v4-pro"
                )
            if self.pricing_schedule is not None:
                raise ValueError("pricing_source and pricing_schedule cannot be combined")
            self.pricing_source = dict(source)


#: vLLM's request field naming the token ids whose logprobs to return at every
#: output position (``serving.schemas.ChatCompletionRequest.logprob_token_ids``).
LOGPROB_TOKEN_IDS = "logprob_token_ids"


def takes_logprob_token_ids(adapter: Any) -> bool:
    """Whether a route sends a request's ``logprob_token_ids`` to its upstream.

    It does when its adapter forwards the field
    (:attr:`BaseAdapter.forwards_logprob_token_ids`) and its ``supported_params``
    name it. Any other route drops the field, and the client gets logprobs back
    without the ids' own, with nothing to tell it so.
    """
    config = getattr(adapter, "config", None)
    # Read as the literal True: a test double answers any attribute with a truthy Mock.
    return getattr(adapter, "forwards_logprob_token_ids", False) is True and (
        LOGPROB_TOKEN_IDS in (getattr(config, "supported_params", None) or ())
    )


def logprob_token_ids_refusal(model_id: str, adapters: Iterable[Any]) -> str | None:
    """The 400 message for ``logprob_token_ids`` one of ``adapters`` would drop, or None.

    ``adapters`` are the routes that may serve the request. Its router picks
    among them, and fails over from one to another, without reading the
    request's fields, so every one of them has to take the field.
    """
    if all(takes_logprob_token_ids(adapter) for adapter in adapters):
        return None
    return f"Model '{model_id}' does not support {LOGPROB_TOKEN_IDS}"


class BaseAdapter(ABC):
    """Abstract base class for LLM provider adapters."""

    # Format the adapter speaks natively. Anthropic-native adapters override
    # messages()/stream_messages() to identity-passthrough; OpenAI-native ones
    # rely on the default impls below which translate Anthropic <-> OpenAI.
    native_format: str = "openai"
    # Whether this adapter puts a request's ``reasoning_effort`` on the wire
    # itself (for a route whose ``supported_params`` name it). The model
    # listings publish an effort domain only for routes whose adapter does
    # (``serving.model_effort_capabilities``); for any other the configuration
    # does not say what reaches the provider.
    forwards_reasoning_effort: bool = False
    # Whether this adapter puts a request's ``logprob_token_ids`` on the wire
    # itself (for a route whose ``supported_params`` name it). A request that
    # carries the field is refused unless every route that may serve it does
    # (:func:`logprob_token_ids_refusal`).
    forwards_logprob_token_ids: bool = False
    # Set by the factory; provider labels identify key pools and may differ.
    registered_kind: str | None = None

    @property
    def serves_text_completions(self) -> bool:
        """Whether this route serves ``/v1/completions`` (``serving.protocols.text_completions``).

        Only an adapter that sends the prompt to an engine's completions path
        does; it then never receives a text completion it would serve as chat.
        """
        return False

    def __init__(self, config: ModelConfig):
        self.config = config
        self.http = AsyncHTTPClient.shared()

    @abstractmethod
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        """Execute non-streaming chat completion request."""
        pass

    @abstractmethod
    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[StreamChunk, None]:
        """Execute streaming chat completion request."""
        pass

    async def _inline_remote_media(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return OpenAI-form messages to send, remote media inlined if the engine is ours.

        A self-hosted engine (vLLM, SGLang) fetches a media URL from this
        deployment's own network, so for such a route the gateway fetches it
        instead, through a client that reaches only public addresses, and sends
        it on as a ``data:`` URL (:mod:`serving.adapters.remote_media`). A
        provider API fetches from its own network, so other routes send the
        messages as they are. Which routes are ours:
        :func:`~serving.adapters.remote_media.engine_reads_our_network`.

        Only the payload changes: the caller keeps ``messages`` -- the usage
        estimate reads them, and a fallback to a cloud route sends their URLs.

        Raises:
            RemoteMediaRefused: A URL was refused or could not be fetched (400).
        """
        from serving.adapters import remote_media
        from serving.adapters.dispatch_watch import report_queued

        if not remote_media.has_remote_media(messages):
            return messages
        if not await self._engine_reads_our_network():
            return messages
        # The fetch is the gateway's time, not the engine's: pause a first-token
        # watch as a wait for an outbound slot does. The slot this attempt takes
        # next restarts it (``report_sent``).
        return await remote_media.inline_remote_media(messages, before_fetch=report_queued)

    async def _inline_remote_anthropic_media(
        self, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """The Anthropic-form counterpart of :meth:`_inline_remote_media`.

        For a Messages body forwarded as it is: a URL image source becomes a
        ``base64`` one when the engine is ours.

        Raises:
            RemoteMediaRefused: A URL source was refused or could not be fetched (400).
        """
        from serving.adapters import remote_media
        from serving.adapters.dispatch_watch import report_queued

        if not remote_media.has_remote_anthropic_media(messages):
            return messages
        if not await self._engine_reads_our_network():
            return messages
        return await remote_media.inline_remote_anthropic_media(
            messages, before_fetch=report_queued
        )

    async def _engine_reads_our_network(self) -> bool:
        """Whether this route's endpoint fetches media from this deployment's network."""
        from serving.adapters.remote_media import engine_reads_our_network

        return await engine_reads_our_network(
            self.config.base_url,
            deployment_type=(
                "auto" if self.config.deployment_type_inferred else self.config.deployment_type
            ),
            provider=self.config.provider,
        )

    def _reads_images(self) -> bool:
        """Whether this route declares image input (``input_modalities``)."""
        return "image" in (getattr(self.config, "input_modalities", None) or ["text"])

    def _anthropic_to_openai(
        self, body: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Translate an Anthropic request for this route, logging one it cannot read.

        ``UntranslatableRequest`` is answered as the client's 400 and kept off
        the breaker, so a translation bug on a valid body would surface the same
        way. Each is logged under its own event, with the error's type only (the
        body is the client's data), so a run of them -- after a deploy, say --
        stands apart from a client's mistake now and then.
        """
        from serving.adapters.anthropic_translator import (
            UntranslatableRequest,
            anthropic_request_to_openai,
        )

        try:
            return anthropic_request_to_openai(body, tool_images=self._reads_images())
        except UntranslatableRequest as exc:
            logger.warning(
                "untranslatable_request",
                extra={
                    "event": "untranslatable_request",
                    "model_id": self.config.id,
                    "error_type": type(exc.__cause__).__name__,
                },
            )
            raise

    async def messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Anthropic Messages API non-streaming. Returns Anthropic-format dict.

        Default impl translates Anthropic -> OpenAI, calls self.chat_completion,
        translates OpenAI -> Anthropic. ``extra_headers`` is accepted for interface
        compatibility but ignored by OpenAI-backed adapters.

        ``usage_sink``, when given, receives the upstream's OpenAI-shaped counts
        under ``OPENAI_USAGE_SINK_KEY``: the reasoning count and total that the
        Anthropic response has no field for, which the router logs and bills.
        """
        from serving.adapters.anthropic_translator import (
            OPENAI_USAGE_SINK_KEY,
            ROUTING_SINK_KEY,
            openai_response_to_anthropic,
            openai_usage_record,
        )

        oai_messages, oai_params = self._anthropic_to_openai(body)
        oai_resp = await self.chat_completion(oai_messages, **oai_params)
        resp = openai_response_to_anthropic(
            oai_resp, model=body.get("model", ""), stop_sequences=body.get("stop_sequences")
        )
        if usage_sink is not None and isinstance(oai_resp, dict):
            upstream_usage = oai_resp.get("usage")
            if isinstance(upstream_usage, dict) and upstream_usage:
                usage_sink[OPENAI_USAGE_SINK_KEY] = openai_usage_record(upstream_usage)
            upstream_routing = oai_resp.get("_routing")
            if isinstance(upstream_routing, dict) and upstream_routing:
                usage_sink[ROUTING_SINK_KEY] = dict(upstream_routing)
        return resp

    async def stream_messages(
        self,
        body: dict[str, Any],
        *,
        request_id: str,
        usage_sink: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> AsyncGenerator[bytes, None]:
        """Anthropic Messages API streaming. Yields raw Anthropic SSE bytes.

        ``usage_sink`` receives the Anthropic counts and, when the upstream
        reported usage, its OpenAI-shaped counts under ``OPENAI_USAGE_SINK_KEY``
        (see :meth:`messages`). Before the first event it also receives, under
        ``INPUT_SEED_SINK_KEY``, the estimate message_start is seeded with.
        """
        from serving.adapters.anthropic_translator import (
            ATTEMPT_START_SINK_KEY,
            INPUT_SEED_SINK_KEY,
            OPENAI_USAGE_SINK_KEY,
            ROUTING_SINK_KEY,
            OpenAIToAnthropicStreamTranslator,
        )
        from serving.utils.tokens import estimate_prompt_tokens_bounded

        oai_messages, oai_params = self._anthropic_to_openai(body)
        oai_params["stream"] = True
        # Seed message_start.usage.input_tokens with an estimate: OpenAI streams
        # report prompt tokens only in the final chunk, but Anthropic clients
        # read input usage from message_start. The exact count replaces this in
        # the terminal message_delta once the upstream reports it. Counted as
        # count_tokens counts the request: the messages plus the serialized tool
        # definitions, which are input too, and often most of a coding agent's
        # prompt. Bounded, because this runs on the event loop for every
        # streamed turn, and a full encode of a coding agent's context took tens
        # of milliseconds there: exact up to INLINE_ESTIMATE_MAX_CHARS of text,
        # sampled beyond.
        tools = oai_params.get("tools")
        try:
            input_estimate = estimate_prompt_tokens_bounded(
                oai_messages, extra_texts=(json.dumps(tools),) if tools else ()
            )
        except Exception:
            input_estimate = 0
        if usage_sink is not None:
            # A guess, not a count: declared so that a stream cut off after
            # message_start is billed from the router's own estimate of the
            # request rather than from this number.
            usage_sink[INPUT_SEED_SINK_KEY] = input_estimate
        translator = OpenAIToAnthropicStreamTranslator(
            model=body.get("model", ""),
            input_tokens_estimate=input_estimate,
            stop_sequences=body.get("stop_sequences"),
        )
        upstream = self.stream_chat_completion(oai_messages, **oai_params)
        # ``async for`` alone does not close the owned upstream generator when
        # this generator is closed early (client disconnect / consumer aclose).
        # ``aclosing`` makes the inner ``finally`` run on every exit -- normal
        # end, upstream error, cancellation and GeneratorExit -- instead of
        # leaving the provider stream to the event loop's finalizer.
        async with aclosing(upstream) as upstream_iter:
            try:
                async for openai_chunk in upstream_iter:
                    frames = list(translator.feed(openai_chunk))
                    if usage_sink is not None:
                        if translator.routing is not None:
                            usage_sink[ROUTING_SINK_KEY] = translator.routing
                        if translator.attempt_started_at is not None:
                            usage_sink[ATTEMPT_START_SINK_KEY] = translator.attempt_started_at
                    for ant in frames:
                        yield ant
            except Exception:
                # The upstream failed mid-stream. Emit content the translator
                # had already received (deferred behind a tool block) before
                # unwinding, but never run finalize(): a failed stream must not
                # end with a fabricated message_delta/message_stop.
                # Cancellation is a BaseException and deliberately skips this
                # branch -- the client is gone and the upstream did not fail.
                if usage_sink is not None and translator.routing is not None:
                    usage_sink[ROUTING_SINK_KEY] = translator.routing
                for ant in translator.abort():
                    yield ant
                raise
            finally:
                if usage_sink is not None and translator.routing is not None:
                    usage_sink[ROUTING_SINK_KEY] = translator.routing
        # Hand the accumulated usage to the router's DB-logging step. The
        # upstream has finished and finalize() changes no count, so this is
        # done before the terminal events are yielded: a client that leaves
        # while they are in flight still gets its exact usage logged.
        translator_usage = translator.usage
        final_usage: dict[str, Any] = {
            "input_tokens": translator_usage.get("input_tokens", 0),
            "output_tokens": translator_usage.get("output_tokens", 0),
        }
        # Cache usage is optional. Materializing absent provider fields as zero
        # would turn an unknown into a measured miss in /v1/messages logging.
        for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            if key in translator_usage:
                final_usage[key] = translator_usage[key]
        openai_usage = translator.openai_usage
        if openai_usage is not None:
            final_usage[OPENAI_USAGE_SINK_KEY] = openai_usage
        if usage_sink is not None:
            usage_sink.update(final_usage)
        for ant in translator.finalize():
            yield ant

    def validate_params(self, params: dict[str, Any]) -> dict[str, Any]:
        """Validate and clamp request parameters to provider limits.

        The output limit goes on as ``max_tokens`` alone: the smaller of
        ``max_tokens`` and its alias ``max_completion_tokens``, clamped to the
        route's ``max_output_length``. Absent from both, it is absent here too;
        an adapter that sends a limit of its own then picks it.
        """
        validated = {}

        limits = [
            params[name]
            for name in ("max_tokens", "max_completion_tokens")
            if params.get(name) is not None
        ]
        if limits:
            validated["max_tokens"] = min(*limits, self.config.max_output_length)

        if "temperature" in params:
            validated["temperature"] = max(0.0, min(2.0, params["temperature"]))

        if "top_p" in params:
            validated["top_p"] = max(0.0, min(1.0, params["top_p"]))

        if "stop" in params:
            validated["stop"] = params["stop"]

        if "seed" in params and "seed" in self.config.supported_params:
            validated["seed"] = params["seed"]

        return validated

    def format_response(
        self,
        content: str | None,
        model: str,
        usage: UsageInfo | None = None,
        tool_calls: list[dict] | None = None,
        reasoning_content: str | None = None,
        finish_reason: str = "stop",
    ) -> dict[str, Any]:
        """Format provider response into OpenAI-compatible schema."""
        response = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": finish_reason,
                }
            ],
        }

        if tool_calls:
            response["choices"][0]["message"]["tool_calls"] = tool_calls

        if reasoning_content is not None:
            response["choices"][0]["message"]["reasoning_content"] = reasoning_content

        if usage:
            response["usage"] = usage.to_dict()

        return response

    def format_stream_chunk(
        self,
        content: str,
        model: str,
        finish_reason: str | None = None,
        role: str | None = None,
        completion_id: str | None = None,
    ) -> dict[str, Any]:
        """Build a structured streaming chunk payload.

        A stream passes the one ``completion_id`` it minted
        (:func:`serving.stream.new_completion_id`) to every chunk. Without one,
        each chunk mints its own, a uuid4 per frame that the router then
        replaces (:func:`serving.stream.stamp_completion_id`).
        """
        return make_stream_chunk(
            model=model,
            content=content,
            finish_reason=finish_reason,
            role=role,
            completion_id=completion_id,
        )

    def format_tool_chunk(self, tool_calls: list[dict[str, Any]], model: str) -> dict[str, Any]:
        """Build a structured streaming chunk containing tool_calls in delta."""
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": tool_calls},
                    "finish_reason": None,
                }
            ],
        }


def key_pool_provider_label(config: Any) -> str:
    """Return a stable operator-facing provider label for key-pool errors/logs."""
    provider = getattr(config, "provider", None)
    if isinstance(provider, str) and provider.strip():
        return provider.strip()

    metadata = getattr(config, "route_metadata", None)
    if isinstance(metadata, dict):
        for key in ("key_provider", "upstream_provider", "route_provider", "provider"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()

    base_url = getattr(config, "base_url", None)
    if isinstance(base_url, str) and base_url.strip():
        try:
            host = (urlsplit(base_url).hostname or "").lower()
        except ValueError:
            host = ""
        for known in ("openrouter", "featherless", "chutes", "minimax", "ollama"):
            if known in host:
                return known
        if host:
            return host

    endpoint_id = getattr(config, "endpoint_id", None)
    if isinstance(endpoint_id, str) and endpoint_id.strip():
        return endpoint_id.strip()
    return "unknown"
