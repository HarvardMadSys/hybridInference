"""OpenAI's text completions (``POST /v1/completions``), served through the chat execution.

The prompt goes to the engine unchanged, with no chat template, and the answer
comes back in OpenAI's completions shape (issue #2284). Everything else is the
chat route's: :func:`chat_request` turns the request into the chat body
``execute_chat`` validates, routes, bills and logs, with the prompt as its one
user message, and a :class:`TextCompletion` beside it that only the adapter
reads. The adapter sends that to the engine's completions path
(``OpenAICompatAdapter``) and hands back a chat-shaped answer, which
:func:`text_completion_response` and :func:`text_completion_chunk` turn into
the completions shape at the end.

Only engines serve it (:func:`serves_text_completions`): a vLLM or SGLang route
without an admission process. A request goes to those routes alone, and a
model with none is refused (:func:`text_completion_refusal`).

A model with no chat template, such as a base model, is typed ``completion`` in
the catalog (:data:`COMPLETION_MODEL_TYPE`). It serves this endpoint alone:
every chat surface refuses it before anything runs, with OpenAI's message for
the case (:func:`chat_refusal`), which points the caller here.

One completion per request: one prompt, ``n`` and ``best_of`` of 1. The chat
stream tracks one choice, its finish and its usage, so more choices would come
back mangled; a client asks for more with more requests.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, FailFast, Field, ValidationError, field_validator

from serving.protocols.request_limits import chat_limit_problem
from serving.utils.errors import summarize_validation_error

if TYPE_CHECKING:
    from collections.abc import Iterable

#: The routing parameter that carries a :class:`TextCompletion` to the adapter.
#: Routers pass their keyword parameters to the adapter unchanged.
TEXT_COMPLETION_PARAM = "text_completion"

#: The engines whose OpenAI-compatible servers implement ``/v1/completions``.
TEXT_COMPLETION_KINDS = frozenset({"vllm", "sglang"})

#: The ``api_logs.metadata.surface`` of a text completion.
SURFACE = "completions"

#: A token-id prompt longer than this fits no context window (the largest hold
#: about a million tokens); refused before the list is validated element by element.
MAX_PROMPT_TOKEN_IDS = 1 << 20

#: Fields of a route's ``extra_body`` that only a chat request reads: the chat
#: template and how it is applied. vLLM ignores them on its completions path,
#: and SGLang may refuse them.
CHAT_ONLY_BODY_FIELDS = frozenset(
    {
        "chat_template",
        "chat_template_kwargs",
        "add_generation_prompt",
        "continue_final_message",
        "documents",
        "separate_reasoning",
    }
)

#: Token ids, read up to the first element that is not one: a refusal names no other.
_TokenIds = Annotated[list[int], FailFast()]

_ONE_PROMPT = "/v1/completions takes one prompt per request: a string or one list of token ids"


class TextCompletionRequest(BaseModel):  # type: ignore[no-any-unimported]
    """The body of ``POST /v1/completions``, as OpenAI defines it.

    ``top_k``, ``min_p`` and ``logprob_token_ids`` are vLLM's and SGLang's own,
    forwarded where the model's ``supported_params`` name them, as on chat.
    Unknown fields are ignored, as on chat.
    """

    model_config = ConfigDict(extra="ignore")

    model: str
    # The types are tried in turn, and each list only up to its first wrong element.
    prompt: (
        str | _TokenIds | Annotated[list[str], FailFast()] | Annotated[list[_TokenIds], FailFast()]
    )
    suffix: str | None = None
    max_tokens: int | None = Field(default=None, ge=0)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    n: int | None = Field(default=None, ge=1)
    best_of: int | None = Field(default=None, ge=1)
    stream: bool | None = False
    stream_options: dict[str, Any] | None = None
    logprobs: int | None = Field(default=None, ge=0, le=20)
    echo: bool | None = None
    stop: str | list[str] | None = None
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    logit_bias: dict[str, float] | None = None
    seed: int | None = None
    user: str | None = None
    top_k: int | None = Field(default=None, ge=0)
    min_p: float | None = Field(default=None, ge=0.0, le=1.0)
    logprob_token_ids: list[int] | None = None

    @field_validator("logprobs", mode="before")
    @classmethod
    def _no_boolean_logprobs(cls, value: Any) -> Any:
        # Chat's logprobs is a switch, this one a count: a client that sends
        # ``true`` here means chat's, and a count of 1 would be a guess.
        if isinstance(value, bool):
            raise ValueError("logprobs is the number of most likely tokens to return, 0 to 20")
        return value


@dataclass(frozen=True, slots=True)
class TextCompletion:
    """What a text completion asks of the engine beyond the chat body.

    ``prompt`` is sent as given: a string, or a list of token ids. The other
    fields are OpenAI's completions parameters that chat has no field for; None
    leaves the engine's default.
    """

    prompt: str | list[int]
    max_tokens: int | None = None
    logprobs: int | None = None
    echo: bool | None = None
    suffix: str | None = None
    logit_bias: dict[str, float] | None = None

    def engine_fields(self) -> dict[str, Any]:
        """The fields the engine's completions request carries, other than the chat body's."""
        fields: dict[str, Any] = {"prompt": self.prompt}
        for name in ("logprobs", "echo", "suffix", "logit_bias"):
            value = getattr(self, name)
            if value is not None:
                fields[name] = value
        return fields


class TextCompletionRequestError(ValueError):
    """A ``/v1/completions`` body the gateway refuses.

    ``message`` is the 400's text: written here, or a validation summary that
    quotes only what the client sent (``summarize_validation_error``).
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def chat_request(body: Any) -> tuple[dict[str, Any], TextCompletion]:
    """Return the chat body a ``/v1/completions`` body is served as, and its :class:`TextCompletion`.

    The chat body's one user message is the prompt -- a token-id prompt as its
    ids, space-separated -- for what reads messages before the adapter: the
    prompt-size estimate, affinity, auto mode, the log row. The engine never
    sees it. The parameters both endpoints share go in the chat body, where
    they are clamped and checked as on chat.

    Raises:
        TextCompletionRequestError: the body is invalid, or asks for more than
            one completion.
    """
    if not isinstance(body, dict):
        raise TextCompletionRequestError("Request body must be a JSON object")
    # Counted before the list is validated element by element.
    prompt = body.get("prompt")
    if isinstance(prompt, list):
        if len(prompt) > MAX_PROMPT_TOKEN_IDS:
            raise TextCompletionRequestError(
                f"prompt holds {len(prompt)} token ids; at most {MAX_PROMPT_TOKEN_IDS} are accepted"
            )
        if len(prompt) > 1 and not isinstance(prompt[0], int):
            raise TextCompletionRequestError(_ONE_PROMPT)
    # The lists that chat limits are counted first too.
    counted = {name: body.get(name) for name in ("stop", "logprob_token_ids")}
    if problem := chat_limit_problem(counted):
        raise TextCompletionRequestError(problem)
    try:
        request = TextCompletionRequest.model_validate(body)
    except ValidationError as exc:
        raise TextCompletionRequestError(summarize_validation_error(exc, body)) from None
    if (request.n or 1) > 1 or (request.best_of or 1) > 1:
        raise TextCompletionRequestError(
            "/v1/completions returns one completion per request: n and best_of must be 1"
        )
    single = _single_prompt(request.prompt)
    text = TextCompletion(
        prompt=single,
        max_tokens=request.max_tokens,
        logprobs=request.logprobs,
        echo=request.echo,
        suffix=request.suffix,
        logit_bias=request.logit_bias,
    )
    content = single if isinstance(single, str) else " ".join(str(token) for token in single)
    chat: dict[str, Any] = {
        "model": request.model,
        "messages": [{"role": "user", "content": content}],
        "stream": bool(request.stream),
    }
    # Chat's limit is at least 1; a limit of 0, which an echo with logprobs
    # uses to score a prompt, travels in the TextCompletion alone.
    if request.max_tokens:
        chat["max_tokens"] = request.max_tokens
    for name in (
        "temperature",
        "top_p",
        "stop",
        "seed",
        "presence_penalty",
        "frequency_penalty",
        "top_k",
        "min_p",
        "logprob_token_ids",
    ):
        value = getattr(request, name)
        if value is not None:
            chat[name] = value
    if request.logprob_token_ids:
        # Chat reads the ids only beside logprobs, and its refusal of a route
        # that would drop them applies to the completions path as it is.
        chat["logprobs"] = True
    return chat, text


def _single_prompt(prompt: str | list[str] | list[list[int]] | list[int]) -> str | list[int]:
    if isinstance(prompt, str):
        return prompt
    if not prompt:
        raise TextCompletionRequestError(_ONE_PROMPT)
    if all(isinstance(token, int) for token in prompt):
        return list(prompt)  # type: ignore[arg-type]
    if len(prompt) != 1:
        raise TextCompletionRequestError(_ONE_PROMPT)
    only = prompt[0]
    if isinstance(only, list) and not only:
        raise TextCompletionRequestError(_ONE_PROMPT)
    return only  # type: ignore[return-value]


def serves_text_completions(adapter: Any) -> bool:
    """Whether a route serves ``/v1/completions``: an engine without an admission process."""
    serves = getattr(adapter, "serves_text_completions", False)
    # Read as the literal True: a test double answers any attribute with a truthy Mock.
    return serves is True


def text_completion_refusal(model_id: str, *, chat: bool = True) -> str:
    """The 400 message for a model none of whose routes serves ``/v1/completions``.

    It points to chat unless the model takes no chat request (*chat* false: a
    completion model), which would only send the caller back here.
    """
    message = (
        f"Model '{model_id}' does not support /v1/completions, which is served only "
        "by self-hosted engines."
    )
    return f"{message} Use /v1/chat/completions." if chat else message


#: The catalog ``model_type`` of a model with no chat template, such as a base
#: model. It is served on ``/v1/completions`` alone: a chat request would reach
#: an engine that can only answer 400, so every chat surface refuses it first.
COMPLETION_MODEL_TYPE = "completion"


def is_completion_model(configs: Iterable[Any]) -> bool:
    """Whether the routes with these adapter configs belong to a completion model.

    A model's routes come from its catalog entry, so they share its type. A model
    with no routes is not one.
    """
    types = [getattr(config, "model_type", None) for config in configs]
    return bool(types) and all(kind == COMPLETION_MODEL_TYPE for kind in types)


def completion_model(route: Any) -> bool:
    """Whether a routed model (``RouteConfig`` or ``PublishedModelView``) is a completion model."""
    active_endpoints = getattr(route, "active_endpoints", None)
    if active_endpoints is not None:
        return getattr(route, "model_type", None) == COMPLETION_MODEL_TYPE or is_completion_model(
            getattr(ep, "config", None) for ep in active_endpoints
        )
    return is_completion_model(
        getattr(adapter, "config", None) for adapter, _ in getattr(route, "adapters", None) or ()
    )


#: The code a chat surface's refusal of a completion model is logged under where
#: the request log keeps a code rather than the message (``/v1/messages``).
NOT_A_CHAT_MODEL = "not_a_chat_model"


class NotAChatModel(Exception):
    """The cause of an ``HTTPException`` that refuses a chat request to a completion model."""


def chat_refusal(endpoint: str = "v1/chat/completions") -> str:
    """Return OpenAI's message for a chat request to a completion model on the chat ``endpoint``."""
    return (
        f"This is not a chat model and thus not supported in the {endpoint} endpoint. "
        "Did you mean to use v1/completions?"
    )


def chat_refusal_detail(endpoint: str = "v1/chat/completions") -> dict[str, Any]:
    """:func:`chat_refusal` in OpenAI's error body, as an ``HTTPException`` detail."""
    return {
        "error": {
            "message": chat_refusal(endpoint),
            "type": "invalid_request_error",
            "param": "model",
            "code": None,
        }
    }


def text_completion_response(chat: Any) -> Any:
    """Return a chat-shaped answer the adapter built from a text completion, in the completions shape."""
    if not isinstance(chat, dict):
        return chat
    out: dict[str, Any] = {
        "id": _completion_id(chat.get("id")),
        "object": "text_completion",
        "created": chat.get("created"),
        "model": chat.get("model"),
        "choices": [_text_choice(choice, "message") for choice in chat.get("choices") or []],
    }
    for name in ("usage", "system_fingerprint", "provider"):
        if name in chat:
            out[name] = chat[name]
    return out


def text_completion_chunk(chunk: Any) -> Any:
    """Return one chat-shaped stream chunk in the completions shape; None to leave it out.

    The role chunk a chat stream opens with carries nothing a completions
    client reads, and is left out. An error frame, a usage-only chunk and
    anything that is not a dict go through as they are.
    """
    if not isinstance(chunk, dict) or "error" in chunk:
        return chunk
    choices = chunk.get("choices") or []
    if not choices and "usage" not in chunk:
        return None
    if choices and "usage" not in chunk and all(_is_role_only(choice) for choice in choices):
        return None
    out: dict[str, Any] = {
        "id": _completion_id(chunk.get("id")),
        "object": "text_completion",
        "created": chunk.get("created"),
        "model": chunk.get("model"),
        "choices": [_text_choice(choice, "delta") for choice in choices],
    }
    for name in ("usage", "system_fingerprint", "provider"):
        if name in chunk:
            out[name] = chunk[name]
    return out


def chat_chunk_from_engine(data: Any) -> Any:
    """Return an engine's completions stream frame as the chat chunk the adapter's stream reads."""
    if not isinstance(data, dict) or not isinstance(data.get("choices"), list):
        return data
    choices = []
    for choice in data["choices"]:
        if not isinstance(choice, dict):
            choices.append(choice)
            continue
        converted = {key: value for key, value in choice.items() if key != "text"}
        text = choice.get("text")
        converted["delta"] = {"content": text} if isinstance(text, str) else {}
        choices.append(converted)
    return {**data, "object": "chat.completion.chunk", "choices": choices}


def _text_choice(choice: Any, part: str) -> Any:
    if not isinstance(choice, dict):
        return choice
    body = choice.get(part)
    text = body.get("content") if isinstance(body, dict) else None
    return {
        "index": choice.get("index", 0),
        "text": text if isinstance(text, str) else "",
        "logprobs": choice.get("logprobs"),
        "finish_reason": choice.get("finish_reason"),
    }


def _is_role_only(choice: Any) -> bool:
    if not isinstance(choice, dict):
        return False
    delta = choice.get("delta")
    return (
        isinstance(delta, dict)
        and not delta.get("content")
        and choice.get("logprobs") is None
        and choice.get("finish_reason") is None
    )


def _completion_id(chat_id: Any) -> Any:
    if isinstance(chat_id, str) and chat_id.startswith("chatcmpl-"):
        return "cmpl-" + chat_id[len("chatcmpl-") :]
    return chat_id
