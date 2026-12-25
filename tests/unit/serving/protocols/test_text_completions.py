"""The ``/v1/completions`` request as the chat execution reads it, and its answer as the client reads it."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from pydantic import TypeAdapter, ValidationError

from serving.protocols.request_limits import (
    MAX_LOGPROB_TOKEN_IDS,
    MAX_STOP_SEQUENCES,
    chat_limit_problem,
)
from serving.protocols.text_completions import (
    MAX_PROMPT_TOKEN_IDS,
    TextCompletion,
    TextCompletionRequest,
    TextCompletionRequestError,
    chat_chunk_from_engine,
    chat_refusal,
    chat_refusal_detail,
    chat_request,
    completion_model,
    is_completion_model,
    text_completion_chunk,
    text_completion_refusal,
    text_completion_response,
)


@pytest.mark.unit
def test_the_shared_parameters_go_in_the_chat_body_and_the_rest_beside_it():
    chat, text = chat_request(
        {
            "model": "base",
            "prompt": "Once upon",
            "max_tokens": 5,
            "temperature": 0.5,
            "top_p": 0.9,
            "stop": ["\n"],
            "seed": 3,
            "presence_penalty": 0.1,
            "frequency_penalty": 0.2,
            "top_k": 40,
            "logprobs": 2,
            "echo": True,
            "suffix": "!",
            "logit_bias": {"1": -1.0},
            "stream": True,
            "user": "someone",
        }
    )

    assert chat == {
        "model": "base",
        "messages": [{"role": "user", "content": "Once upon"}],
        "stream": True,
        "max_tokens": 5,
        "temperature": 0.5,
        "top_p": 0.9,
        "stop": ["\n"],
        "seed": 3,
        "presence_penalty": 0.1,
        "frequency_penalty": 0.2,
        "top_k": 40,
    }
    assert text == TextCompletion(
        prompt="Once upon",
        max_tokens=5,
        logprobs=2,
        echo=True,
        suffix="!",
        logit_bias={"1": -1.0},
    )


@pytest.mark.unit
def test_a_token_id_prompt_is_logged_as_its_ids_and_sent_as_them():
    chat, text = chat_request({"model": "base", "prompt": [1, 22, 333]})

    assert chat["messages"] == [{"role": "user", "content": "1 22 333"}]
    assert text.prompt == [1, 22, 333]


@pytest.mark.unit
def test_a_limit_of_zero_travels_beside_the_chat_body():
    chat, text = chat_request({"model": "base", "prompt": "x", "max_tokens": 0, "echo": True})

    assert "max_tokens" not in chat
    assert text.max_tokens == 0


@pytest.mark.unit
def test_logprob_token_ids_turn_on_chats_logprobs_so_its_refusal_applies():
    chat, _text = chat_request({"model": "base", "prompt": "x", "logprob_token_ids": [5]})

    assert chat["logprob_token_ids"] == [5]
    assert chat["logprobs"] is True


@pytest.mark.unit
def test_a_prompt_longer_than_any_context_window_is_refused_before_it_is_validated():
    with pytest.raises(TextCompletionRequestError, match="at most"):
        chat_request({"model": "base", "prompt": [1] * (MAX_PROMPT_TOKEN_IDS + 1)})


@pytest.mark.unit
def test_a_prompt_of_token_ids_is_not_first_read_as_every_other_kind(untraced):
    """A type tried before the right one builds an error for every id."""
    ids = list(range(100_000))
    as_ids = TypeAdapter(list[int])

    def cost(read) -> float:
        times = []
        for _ in range(3):
            started = time.thread_time()
            read()
            times.append(time.thread_time() - started)
        return min(times)

    request = cost(lambda: TextCompletionRequest(model="m", prompt=ids))
    assert request < 10 * cost(lambda: as_ids.validate_python(ids))


@pytest.mark.unit
@pytest.mark.parametrize(
    "prompt", [[1, "a", "b", "c"], [1, 2, 3, "a"], [[1, "a", "b", "c"]]], ids=str
)
def test_a_prompt_is_read_up_to_its_first_wrong_element(prompt):
    with pytest.raises(ValidationError) as refused:
        TextCompletionRequest(model="m", prompt=prompt)

    # One error for each of the four types a prompt may have.
    assert refused.value.error_count() == 4


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field", "limit"),
    [("stop", MAX_STOP_SEQUENCES), ("logprob_token_ids", MAX_LOGPROB_TOKEN_IDS)],
)
def test_the_other_lists_are_counted_before_they_are_validated(field, limit):
    """As on chat, with its limits and messages."""
    body = {"model": "base", "prompt": "x", field: [None] * (limit + 1)}

    with pytest.raises(TextCompletionRequestError) as refused:
        chat_request(body)

    assert refused.value.message == chat_limit_problem(body)


@pytest.mark.unit
def test_a_body_that_is_not_an_object_is_refused():
    with pytest.raises(TextCompletionRequestError, match="JSON object"):
        chat_request([1, 2])


_CHAT = {
    "id": "chatcmpl-abc",
    "object": "chat.completion",
    "created": 1,
    "model": "base",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": " upon"},
            "logprobs": {"tokens": [" upon"]},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
}


@pytest.mark.unit
def test_an_answer_is_reshaped_as_a_text_completion():
    assert text_completion_response(_CHAT) == {
        "id": "cmpl-abc",
        "object": "text_completion",
        "created": 1,
        "model": "base",
        "choices": [
            {
                "index": 0,
                "text": " upon",
                "logprobs": {"tokens": [" upon"]},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    }


def _chunk(delta: dict, **choice) -> dict:
    return {
        "id": "chatcmpl-abc",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "base",
        "choices": [{"index": 0, "delta": delta, "finish_reason": None, **choice}],
    }


@pytest.mark.unit
def test_stream_chunks_are_reshaped_and_the_role_chunk_left_out():
    assert text_completion_chunk(_chunk({"role": "assistant", "content": ""})) is None
    assert text_completion_chunk(_chunk({"content": " upon"})) == {
        "id": "cmpl-abc",
        "object": "text_completion",
        "created": 1,
        "model": "base",
        "choices": [{"index": 0, "text": " upon", "logprobs": None, "finish_reason": None}],
    }
    # A token that completes no character: logprobs and no text.
    reshaped = text_completion_chunk(_chunk({}, logprobs={"tokens": ["\xe2"]}))
    assert reshaped["choices"][0]["text"] == ""
    assert reshaped["choices"][0]["logprobs"] == {"tokens": ["\xe2"]}


@pytest.mark.unit
def test_a_usage_chunk_an_error_frame_and_sse_text_pass_through():
    usage = {"id": "chatcmpl-abc", "choices": [], "usage": {"prompt_tokens": 1}}
    error = {"error": {"message": "upstream failed", "code": 502}}

    assert text_completion_chunk(usage)["usage"] == {"prompt_tokens": 1}
    assert text_completion_chunk(usage)["object"] == "text_completion"
    assert text_completion_chunk(error) is error
    assert text_completion_chunk(": keepalive\n\n") == ": keepalive\n\n"
    assert text_completion_chunk({"choices": []}) is None


@pytest.mark.unit
def test_an_engine_frame_is_read_as_the_chat_chunk_it_corresponds_to():
    frame = {
        "id": "cmpl-1",
        "object": "text_completion",
        "choices": [{"index": 0, "text": "a", "logprobs": None, "finish_reason": None}],
    }

    assert chat_chunk_from_engine(frame) == {
        "id": "cmpl-1",
        "object": "chat.completion.chunk",
        "choices": [
            {"index": 0, "delta": {"content": "a"}, "logprobs": None, "finish_reason": None}
        ],
    }
    assert chat_chunk_from_engine({"choices": [], "usage": {}})["choices"] == []


def _route(*types: str | None) -> SimpleNamespace:
    adapters = [(SimpleNamespace(config=SimpleNamespace(model_type=kind)), 1.0) for kind in types]
    return SimpleNamespace(adapters=adapters)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("types", "expected"),
    [
        (("completion",), True),
        (("completion", "completion"), True),
        (("chat",), False),
        (("completion", "chat"), False),
        ((None,), False),
        ((), False),
    ],
    ids=["one", "every-route", "chat", "mixed", "untyped", "no-routes"],
)
def test_a_completion_model_is_one_every_route_of_which_is_typed_so(types, expected):
    assert completion_model(_route(*types)) is expected
    assert is_completion_model(adapter.config for adapter, _ in _route(*types).adapters) is expected


@pytest.mark.unit
def test_a_route_without_adapters_or_configs_is_not_a_completion_model():
    assert completion_model(SimpleNamespace()) is False
    assert completion_model(SimpleNamespace(adapters=[(object(), 1.0)])) is False


@pytest.mark.unit
def test_the_chat_refusal_is_openais_message_and_body():
    assert chat_refusal() == (
        "This is not a chat model and thus not supported in the v1/chat/completions endpoint. "
        "Did you mean to use v1/completions?"
    )
    assert chat_refusal_detail("v1/responses") == {
        "error": {
            "message": (
                "This is not a chat model and thus not supported in the v1/responses endpoint. "
                "Did you mean to use v1/completions?"
            ),
            "type": "invalid_request_error",
            "param": "model",
            "code": None,
        }
    }


@pytest.mark.unit
def test_the_text_completion_refusal_points_to_chat_only_for_a_model_that_takes_chat():
    assert text_completion_refusal("m").endswith(" Use /v1/chat/completions.")
    assert text_completion_refusal("m", chat=False) == (
        "Model 'm' does not support /v1/completions, which is served only by self-hosted engines."
    )
