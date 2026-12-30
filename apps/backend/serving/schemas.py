"""Pydantic schemas for API requests and responses.

These types model the OpenAI-compatible chat completion APIs and the
models listing endpoint. We keep them permissive enough to interoperate
with upstream providers while validating required fields and ranges.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from serving.accounting import get_accounting_policy
from serving.accounting_api import Currency, accounting_currency
from serving.protocols.request_limits import (
    MAX_EFFORT_CHARS,
    MAX_LOGPROB_TOKEN_IDS,
    MAX_OPTION_CHARS,
    MAX_RESPONSE_FORMAT_CHARS,
    MAX_STOP_CHARS,
    json_chars_over,
)
from serving.utils.errors import echoed_value
from serving.utils.messages import merge_leading_system_messages
from serving.utils.token_utils import BILLING_USAGE_FIELDS

# Maps a multimodal content block "type" to the input modality it requires.
# Used by the router pre-flight to reject media a model can't accept before
# any provider call (so streaming and non-streaming both get a clean 400
# instead of silently dropping the media downstream), and by the admin
# capability schema as the modalities a route can declare besides text.
CONTENT_BLOCK_MODALITY = {
    "image_url": "image",
    "image": "image",
    "input_image": "image",
    "input_audio": "audio",
    "audio": "audio",
    "video_url": "video",
    "video": "video",
    "input_video": "video",
}


def block_modality(block: Any) -> str | None:
    """The modality a content block declares, or None.

    A ``type`` that is not a string declares none: a client's list or object
    there raised ``TypeError`` on the lookup, a 500 for the client's mistake.
    """
    kind = block.get("type") if isinstance(block, dict) else None
    return CONTENT_BLOCK_MODALITY.get(kind) if isinstance(kind, str) else None


def message_modalities(body: dict[str, Any]) -> frozenset[str]:
    """Return the non-text media a Messages body carries, by the gateway's one vocabulary.

    The block types ``CONTENT_BLOCK_MODALITY`` names (an ``image`` block), in a
    message's content or in a tool result's. A route that declares none of them
    is not sent the request.
    """
    found: set[str] = set()

    def scan(blocks: Any) -> None:
        if not isinstance(blocks, list):
            return
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            modality = CONTENT_BLOCK_MODALITY.get(kind) if isinstance(kind, str) else None
            if modality is not None:
                found.add(modality)
            if kind == "tool_result":
                scan(block.get("content"))

    for message in body.get("messages") or ():
        if isinstance(message, dict):
            scan(message.get("content"))
    return frozenset(found)


def required_modalities(messages: list[dict[str, Any]]) -> frozenset[str]:
    """Return the set of non-text input modalities chat messages require.

    Passed to the router so media is dispatched only to routes that declare the
    modality, never to a text-only fallback of an otherwise-capable model; an
    experiment's copy point reads it too (``serving.experiments.variants``).
    """
    required: set[str] = set()
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, dict):
            blocks: list[Any] = [content]
        elif isinstance(content, list):
            blocks = content
        else:
            continue
        for block in blocks:
            modality = block_modality(block)
            if modality and modality != "text":
                required.add(modality)
    return frozenset(required)


#: Content part types that can name a stored file: the media parts and the file ones.
_FILE_PART_TYPES = frozenset({*CONTENT_BLOCK_MODALITY, "file", "input_file", "document"})


def _nested_content_blocks(part: dict[str, Any], kind: str) -> list[Any] | None:
    """The content blocks a recognized container holds, or None.

    Only a ``tool_result`` list, and a document whose ``source`` is a content
    source, are content blocks. A tool call's arguments, or an object a caller
    put in a result, are not.
    """
    if kind == "tool_result":
        held = part.get("content")
    elif kind == "document":
        source = part.get("source")
        held = (
            source.get("content")
            if isinstance(source, dict) and source.get("type") == "content"
            else None
        )
    else:
        return None
    return held if isinstance(held, list) else None


def _part_names_a_file(part: Any) -> bool:
    """Whether *part*, or a recognized content block inside it, names a file by ``file_id``."""
    pending = [part]
    while pending:
        held = pending.pop()
        if not isinstance(held, dict):
            continue
        kind = held.get("type")
        if not isinstance(kind, str):
            continue
        if kind in _FILE_PART_TYPES and held.get("file_id") is not None:
            return True
        if kind in _FILE_PART_TYPES and any(
            isinstance(value, dict) and value.get("file_id") is not None for value in held.values()
        ):
            return True
        nested = _nested_content_blocks(held, kind)
        if nested is not None:
            pending.extend(nested)
    return False


def file_reference_index(content: Any) -> int | None:
    """Return the index of the first content part that names a file by ``file_id``, or None.

    The id is on the part (``input_file``, ``input_image``) or on an object it
    holds (``file``, or the ``source`` of an Anthropic block). Only a part of a
    type that carries a file is read: a ``file_id`` in a tool call's arguments
    or a tool's result is the caller's own data. A bare part not wrapped in a
    list is index 0.

    A ``tool_result`` whose ``content`` is a list, and a ``document`` whose
    ``source`` is ``{"type": "content", "content": [...]}``, hold content blocks
    of their own. Those are checked the same way, and the index returned is the
    top-level part's. The walk is iterative, so a deeply nested result cannot
    overflow the stack.
    """
    parts = content if isinstance(content, list) else [content]
    for index, part in enumerate(parts):
        if _part_names_a_file(part):
            return index
    return None


class ChatMessage(BaseModel):  # type: ignore[no-any-unimported]
    """Single chat message with role and content.

    Supports tool role for tool execution results in function calling flows.

    ``developer`` is accepted on input: OpenAI added it for reasoning models,
    and clients that follow that spec (pi, for one) send instructions under
    it. :class:`ChatCompletionRequest` folds it to ``system`` for the whole
    request — sglang answers a bare ``developer`` message with
    ``Unexpected message role`` (probed against the local Qwen3.6 server), so
    only the classic four roles may leave here.
    """

    role: Literal["system", "developer", "user", "assistant", "tool"]
    # Allow either plain string (OpenAI style) or structured blocks (provider-specific)
    content: Any | None = None
    # For role="tool" messages, associates result back to a prior tool call
    tool_call_id: str | None = None
    # Optional tool name for role="tool" messages
    name: str | None = None
    # DeepSeek requires assistant reasoning history to be echoed in thinking-mode tool flows.
    reasoning_content: str | None = None
    # For assistant messages carrying tool calls in OpenAI format
    tool_calls: list[dict[str, Any]] | None = None

    # Ignore unknown extra fields to be permissive with client payloads
    model_config = ConfigDict(extra="ignore")

    @field_validator("content")
    @classmethod
    def _no_file_reference(cls, value: Any) -> Any:
        """Refuse a file named by ``file_id``.

        The gateway holds no file a chat request may use (``/v1/files`` is for
        batches only), and a provider's file ids belong to the account the
        gateway calls it with, which callers cannot upload to.
        """
        index = file_reference_index(value)
        if index is not None:
            raise ValueError(
                f"part {index} names a file by file_id, which is not supported; "
                "send the content inline, to a model that accepts it"
            )
        return value


class ResponseFormat(BaseModel):  # type: ignore[no-any-unimported]
    """Optional structured output hints for providers."""

    type: str | None = None
    # Some providers carry a JSON schema for guided decoding
    schema_: dict[str, Any] | None = Field(default=None, alias="schema")
    # OpenAI structured-output schema, nested under ``json_schema`` for
    # ``type: "json_schema"`` (name / schema / strict). Preserved so structured
    # outputs survive validation when forwarded to the provider.
    json_schema: dict[str, Any] | None = None


def _json_within(value: Any, limit: int) -> Any:
    """*value* itself, or ``ValueError`` when it takes more than *limit* characters as JSON."""
    if json_chars_over(value, limit):
        raise ValueError(f"Value should take at most {limit} characters as JSON")
    return value


def _client_tool(tool: dict[str, Any]) -> dict[str, Any]:
    """*tool* itself, or ``ValueError`` for one that the provider would run, not the client.

    The gateway charges for a request's tokens, which does not cover the work
    such a tool does. Messages and batch requests refuse one for the same
    reason, and the Responses API leaves it out.
    """
    kind = tool.get("type")
    if kind in ("function", "custom") or (kind is None and isinstance(tool.get("function"), dict)):
        return tool
    raise ValueError(
        f"tool type {echoed_value(kind)} is not supported; only function and custom tools, "
        "which you run yourself, are"
    )


class ChatCompletionRequest(BaseModel):  # type: ignore[no-any-unimported]
    """OpenAI-compatible chat completions request payload.

    Its options are bounded in size (:mod:`serving.protocols.request_limits`):
    a route that does not take one drops it, and the request holds it for as
    long as it is served. An option's JSON is counted only up to its bound
    (:func:`~serving.protocols.request_limits.json_chars_over`), whatever was
    sent.
    """

    model: str
    messages: list[ChatMessage]
    stream: bool | None = False

    # Sampling / decoding params
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    top_k: int | None = Field(default=None, ge=0)
    min_p: float | None = Field(default=None, ge=0.0, le=1.0)

    # Limits and stopping. ``max_completion_tokens`` is OpenAI's current name
    # for ``max_tokens``; :meth:`_one_output_limit` folds it in.
    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)
    stop: str | list[str] | None = None
    seed: int | None = None

    # Penalties
    frequency_penalty: float | None = None
    presence_penalty: float | None = None

    # Log probabilities of the output tokens, and how many alternatives to
    # return for each (OpenAI caps it at 20, as does vLLM by default).
    logprobs: bool | None = None
    top_logprobs: int | None = Field(default=None, ge=0, le=20)
    # vLLM's extension: the token ids whose logprobs to return at every output
    # position, in place of the top ``top_logprobs``, for scoring a fixed set
    # of labels such as the letters of a multiple-choice answer. Ids belong to
    # the model's tokenizer, and vLLM refuses one outside its vocabulary.
    logprob_token_ids: list[Annotated[int, Field(strict=True, ge=0)]] | None = Field(
        default=None, max_length=MAX_LOGPROB_TOKEN_IDS
    )

    # Reasoning effort: "low", "medium", "high"
    reasoning_effort: str | None = Field(default=None, max_length=MAX_EFFORT_CHARS)

    # Reasoning / thinking control (ZAI GLM-4.7/GLM-5, MiniMax M2.5)
    thinking: dict[str, Any] | None = None

    # Tools / structured output
    tools: list[Annotated[dict[str, Any], AfterValidator(_client_tool)]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = None
    response_format: ResponseFormat | None = None

    # Pydantic v2 configuration: ignore extra fields in requests
    model_config = ConfigDict(extra="ignore")

    @field_validator("stop", mode="before")
    @classmethod
    def _short_stop_sequences(cls, value: Any) -> Any:
        """Refuse a stop sequence of more than ``MAX_STOP_CHARS`` characters."""
        sequences = value if isinstance(value, list) else [value]
        if any(isinstance(item, str) and len(item) > MAX_STOP_CHARS for item in sequences):
            raise ValueError(f"A stop sequence should have at most {MAX_STOP_CHARS} characters")
        return value

    @field_validator("thinking", "tool_choice", mode="before")
    @classmethod
    def _small_option(cls, value: Any) -> Any:
        """Refuse a ``thinking`` or ``tool_choice`` of more than ``MAX_OPTION_CHARS`` of JSON."""
        return _json_within(value, MAX_OPTION_CHARS)

    @field_validator("response_format", mode="before")
    @classmethod
    def _bounded_response_format(cls, value: Any) -> Any:
        """Refuse a ``response_format`` of more than ``MAX_RESPONSE_FORMAT_CHARS`` of JSON."""
        return _json_within(value, MAX_RESPONSE_FORMAT_CHARS)

    @model_validator(mode="after")
    def _token_ids_need_logprobs(self) -> ChatCompletionRequest:
        """Refuse ``logprob_token_ids`` without ``logprobs``, as vLLM does.

        Refused here, before a route is chosen, so every route answers alike. A
        route that does not declare the field would drop it rather than refuse.
        """
        if self.logprob_token_ids and not self.logprobs:
            raise ValueError("logprob_token_ids needs logprobs set to true")
        return self

    @model_validator(mode="after")
    def _one_output_limit(self) -> ChatCompletionRequest:
        """Fold ``max_completion_tokens`` into ``max_tokens``: the smaller one when both are set.

        OpenAI renamed the output limit ``max_completion_tokens``, and clients
        that follow it send that name alone or beside ``max_tokens``. Dropped,
        such a request ran with no limit of its own. Folded here, every reader of
        the request -- the route's clamp to ``max_output_length``, auto-mode
        selection, admission's estimate (``OUTPUT_LIMIT_FIELDS``) -- sees the one
        limit the upstream is sent, as ``max_tokens``. ``max_completion_tokens``
        keeps what the client sent.
        """
        limit = self.max_completion_tokens
        if limit is not None and (self.max_tokens is None or limit < self.max_tokens):
            self.max_tokens = limit
        return self

    @model_validator(mode="after")
    def _fold_developer_messages(self) -> ChatCompletionRequest:
        """Fold ``developer`` messages into a single leading ``system`` one.

        Folding is not a formality: probed against the local sglang server,
        ``developer`` comes back ``Unexpected message role``, and two system
        messages — or one that is not first — come back ``System message must
        be at the beginning``. So a request pairing ``system`` with
        ``developer``, which the OpenAI spec allows, would trade one 400 for
        another if it were only relabelled. The merge is the same one the
        Responses path applies for the same shape and the same reason.

        Scoped to requests that actually used ``developer``: nothing about
        accepting a new role justifies rewriting traffic that never used it.
        Within that scope the merge is whole-list, not just the relabelled
        message — a client's own system messages are hoisted and merged along
        with it, and the folded shape is what gets logged. That is deliberate:
        relabelling is what would otherwise introduce the duplicate, so this
        layer cleans up after itself rather than emitting a shape only one
        downstream adapter knows how to fix.

        A request that never used ``developer`` is not touched here whatever
        its system ordering, and is normalized at the adapter boundary
        instead, by
        :meth:`~serving.adapters.openai_compat.OpenAICompatAdapter._prepare_messages`.
        """
        if not any(message.role == "developer" for message in self.messages):
            return self
        folded = [
            {**message.model_dump(), "role": "system"}
            if message.role == "developer"
            else message.model_dump()
            for message in self.messages
        ]
        self.messages = [
            ChatMessage.model_validate(message) for message in merge_leading_system_messages(folded)
        ]
        return self


# Response models


class ChoiceMessage(BaseModel):  # type: ignore[no-any-unimported]
    """Assistant message in a completion choice."""

    role: Literal["assistant"] = "assistant"
    content: str | None = ""
    reasoning_content: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class ChatCompletionChoice(BaseModel):  # type: ignore[no-any-unimported]
    """One choice in the chat completion result set."""

    index: int
    message: ChoiceMessage
    finish_reason: str | None = None
    logprobs: dict[str, Any] | None = None


class UsageQuota(BaseModel):  # type: ignore[no-any-unimported]
    """The caller's tightest cost limit once the request's charge is counted.

    The fields a 429 for that limit carries (``serving.quota.refusal_payload``),
    as :mod:`serving.servers.usage_billing` builds them. A non-USD ledger adds
    the exact native ``quota``, ``spent`` and ``remaining`` with their
    ``currency``; a USD ledger's quota has neither.
    """

    scope: Literal["key", "project", "account"]
    window: Literal["day", "month"]
    quota_usd: float
    spent_usd: float
    remaining_usd: float
    reset_at: str
    quota: float | None = None
    spent: float | None = None
    remaining: float | None = None
    currency: Currency | None = None

    @model_serializer(mode="wrap")
    def _ledger_shape(self, handler: Any) -> Any:
        """Leave out the native amounts and their currency where there are none."""
        result = handler(self)
        if isinstance(result, dict):
            for name in ("quota", "spent", "remaining", "currency"):
                if result.get(name) is None:
                    result.pop(name, None)
        return result


class BillingUsage(BaseModel):  # type: ignore[no-any-unimported]
    """What a usage block says about money: the request's charge and the caller's quota.

    As :mod:`serving.servers.usage_billing` states them: ``cost_usd``, with
    the exact native ``cost`` and its ``currency`` on a non-USD ledger, and
    ``quota``. Each is left out when the response has none.
    """

    cost_usd: float | None = None
    cost: float | None = None
    currency: Currency | None = None
    quota: UsageQuota | None = None

    @model_serializer(mode="wrap")
    def _billing_shape(self, handler: Any) -> Any:
        """Put the money fields after the token counts, leaving out those without a value."""
        result = handler(self)
        if isinstance(result, dict):
            money = {name: result.pop(name) for name in BILLING_USAGE_FIELDS if name in result}
            result.update({name: value for name, value in money.items() if value is not None})
        return result


class Usage(BillingUsage):  # type: ignore[no-any-unimported]
    """Token usage accounting for the request/response.

    Extended to include cache and reasoning tokens for accurate cost tracking,
    and what the request was charged with the caller's quota after it
    (:class:`BillingUsage`).
    """

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int

    # Optional fields for advanced billing
    reasoning_tokens: int | None = None  # For models like DeepSeek-R1
    cache_read_tokens: int | None = None  # Tokens read from cache (cheaper)
    cache_write_tokens: int | None = None  # Tokens written to cache


class ChatCompletionResponse(BaseModel):  # type: ignore[no-any-unimported]
    """OpenAI-compatible chat completions response payload."""

    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[ChatCompletionChoice]
    usage: Usage | None = None


class ModelItem(BaseModel):  # type: ignore[no-any-unimported]
    """Model metadata for listing endpoints."""

    id: str
    name: str
    object: Literal["model"] = "model"
    created: int
    owned_by: str
    input_modalities: list[str]
    output_modalities: list[str]
    quantization: str
    context_length: int
    max_output_length: int
    pricing: dict[str, str]
    prices: dict[str, str] = Field(default_factory=dict)
    currency: Currency = Field(default_factory=accounting_currency)
    supported_sampling_parameters: list[str] = []
    supported_features: list[str] = []
    # True for models served lazily on shared GPUs (loaded on first request,
    # stopped when idle). Synthetic monitors should not chat-probe these: the
    # probe traffic itself pins the shared GPUs and fails the rest of the set.
    on_demand: bool = False
    openrouter: dict[str, Any] | None = None
    # Published reasoning levels and, for strict models, default_effort, in
    # OpenRouter's shape: ``{"supported_efforts": [...]}``, an empty list when
    # none is. ``None`` when the configuration does not say (an adapter that
    # does not forward the parameter itself, or a missing or malformed domain).
    # See ``serving.model_effort_capabilities``.
    reasoning: dict[str, Any] | None = None

    @model_serializer(mode="wrap")
    def _usd_shape(self, handler: Any) -> Any:
        """A USD ledger lists exactly the fields it always has: no ``prices``, no ``currency``."""
        result = handler(self)
        if isinstance(result, dict) and not get_accounting_policy().native:
            result.pop("prices", None)
            result.pop("currency", None)
        return result


class ModelList(BaseModel):  # type: ignore[no-any-unimported]
    """List of models supported by the server."""

    object: Literal["list"] = "list"
    data: list[ModelItem]


# Error schemas for documenting non-2xx responses
class ErrorDetail(BaseModel):  # type: ignore[no-any-unimported]
    """Error detail payload aligned with OpenAI error shape."""

    type: str | None = None
    message: str
    code: int | None = None
    # Optional rate limit / routing metadata
    model: str | None = None
    retry_after: int | None = None
    tokens_requested: int | None = None
    queue_size: int | None = None


class ErrorResponse(BaseModel):  # type: ignore[no-any-unimported]
    """Top-level error wrapper."""

    error: ErrorDetail


# Embedding schemas

#: The most inputs one embeddings request may carry: OpenAI's own limit, so a
#: client written for it never meets this one. The response grows with the
#: inputs -- each brings back a vector of about 20 bytes a dimension as JSON
#: floats -- and the gateway reads, validates and re-encodes all of it; 12,000
#: one-character inputs made about 255 MiB of it.
MAX_EMBEDDING_INPUTS = 2048


class EmbeddingRequest(BaseModel):  # type: ignore[no-any-unimported]
    """OpenAI-compatible embeddings request payload."""

    model: str
    input: str | Annotated[list[str], Field(max_length=MAX_EMBEDDING_INPUTS)]
    encoding_format: Literal["float", "base64"] | None = None
    dimensions: int | None = None

    model_config = ConfigDict(extra="ignore")


class EmbeddingData(BaseModel):  # type: ignore[no-any-unimported]
    """Single embedding result."""

    object: Literal["embedding"] = "embedding"
    index: int
    # list[float] for default float format, str for base64 encoding_format.
    # allow_inf_nan=False rejects NaN/inf: Pydantic permits them by default,
    # but Starlette's JSON serialization (allow_nan=False) would 500 on them
    # after the handler has already logged a billable 200.
    embedding: list[Annotated[float, Field(allow_inf_nan=False)]] | str


class EmbeddingUsage(BillingUsage):  # type: ignore[no-any-unimported]
    """Token usage for an embedding request, its charge and the caller's quota."""

    # Bound to [0, INT4_MAX]: api_logs.prompt_tokens/total_tokens are Postgres
    # INTEGER columns. Negatives would be logged/billed as a successful request
    # while calculate_cost clamps the cost to zero; a value above INT4_MAX would
    # pass validation but fail the background log insert (integer out of range)
    # after the client already got a 200 and the quota was incremented.
    prompt_tokens: int = Field(ge=0, le=2147483647)
    total_tokens: int = Field(ge=0, le=2147483647)


class EmbeddingResponse(BaseModel):  # type: ignore[no-any-unimported]
    """OpenAI-compatible embeddings response payload."""

    object: Literal["list"] = "list"
    data: list[EmbeddingData]
    model: str
    usage: EmbeddingUsage
