from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from serving.protocols.request_limits import (
    MAX_EFFORT_CHARS,
    MAX_OPTION_CHARS,
    MAX_RESPONSE_FORMAT_CHARS,
    MAX_STOP_CHARS,
    json_chars_over,
)
from serving.schemas import ChatCompletionRequest, ChatCompletionResponse, ModelList
from serving.schemas_admin import UpdateUserRequest
from serving.utils.errors import summarize_validation_error


@pytest.mark.unit
def test_chat_completion_request_basic_and_extra_ignored():
    req = ChatCompletionRequest.model_validate(
        {
            "model": "m",
            "messages": [
                {"role": "system", "content": "s"},
                {"role": "user", "content": "u"},
            ],
            "temperature": 0.7,
            "extra_field": "ignored",
        }
    )
    assert req.model == "m"
    assert req.temperature == 0.7
    # Ensure extra not present on instance
    assert not hasattr(req, "extra_field")


@pytest.mark.unit
def test_chat_completion_request_preserves_assistant_reasoning_content():
    req = ChatCompletionRequest.model_validate(
        {
            "model": "deepseek-v4-pro",
            "messages": [
                {"role": "user", "content": "inspect this"},
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": "I should inspect the file first.",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "read", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "result"},
            ],
        }
    )

    dumped = [message.model_dump() for message in req.messages]
    assert dumped[1]["reasoning_content"] == "I should inspect the file first."


@pytest.mark.unit
def test_chat_completion_request_accepts_developer_role_as_system():
    """OpenAI's developer role is accepted and folded to system.

    Clients written against the reasoning-model spec (pi, for one) put their
    instructions under ``developer``; sglang answers the role itself with
    "Unexpected message role", so only ``system`` may leave the gateway.
    """
    req = ChatCompletionRequest.model_validate(
        {
            "model": "m",
            "messages": [
                {"role": "developer", "content": "instructions"},
                {"role": "user", "content": "u"},
            ],
        }
    )

    assert req.messages[0].role == "system"
    assert [m.model_dump()["role"] for m in req.messages] == ["system", "user"]


@pytest.mark.unit
def test_developer_message_merges_with_an_existing_system_message():
    """system + developer becomes one leading system message, not two.

    Relabelling alone would trade "Unexpected message role" for "System
    message must be at the beginning" — both 400s from the same local server.
    """
    req = ChatCompletionRequest.model_validate(
        {
            "model": "m",
            "messages": [
                {"role": "system", "content": "be terse"},
                {"role": "developer", "content": "prefer tables"},
                {"role": "user", "content": "u"},
            ],
        }
    )

    assert [m.role for m in req.messages] == ["system", "user"]
    assert req.messages[0].content == "be terse\n\nprefer tables"


@pytest.mark.unit
def test_developer_message_after_a_turn_is_hoisted_to_the_front():
    """A developer message mid-conversation still leaves as a leading system."""
    req = ChatCompletionRequest.model_validate(
        {
            "model": "m",
            "messages": [
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "reply"},
                {"role": "developer", "content": "now be terse"},
                {"role": "user", "content": "second"},
            ],
        }
    )

    assert [m.role for m in req.messages] == ["system", "user", "assistant", "user"]
    assert req.messages[0].content == "now be terse"


@pytest.mark.unit
def test_requests_without_a_developer_role_are_left_alone():
    """Several system messages are forwarded as-is when nobody said developer.

    That shape is what this gateway already sends today, and hoisting one out
    of the middle of a conversation would change what the prompt means. The
    new role is no reason to rewrite traffic that never used it.
    """
    messages = [
        {"role": "user", "content": "first"},
        {"role": "system", "content": "mid-conversation instruction"},
        {"role": "system", "content": "another"},
        {"role": "user", "content": "second"},
    ]

    req = ChatCompletionRequest.model_validate({"model": "m", "messages": messages})

    assert [m.role for m in req.messages] == ["user", "system", "system", "user"]


@pytest.mark.unit
def test_chat_completion_request_rejects_unknown_role():
    with pytest.raises(ValidationError):
        ChatCompletionRequest.model_validate(
            {"model": "m", "messages": [{"role": "moderator", "content": "u"}]}
        )


@pytest.mark.unit
def test_chat_completion_request_invalid_ranges():
    with pytest.raises(ValidationError):
        ChatCompletionRequest.model_validate(
            {"model": "m", "messages": [{"role": "user", "content": "u"}], "temperature": 5}
        )
    with pytest.raises(ValidationError):
        ChatCompletionRequest.model_validate(
            {"model": "m", "messages": [{"role": "user", "content": "u"}], "top_p": 2}
        )


def _padded(shape: dict[str, Any], limit: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """*shape* with a ``pad`` text that makes it take *limit* characters as JSON, and one more."""
    low, high = 0, limit
    while low < high:
        middle = (low + high + 1) // 2
        if json_chars_over({**shape, "pad": "a" * middle}, limit):
            high = middle - 1
        else:
            low = middle
    return {**shape, "pad": "a" * low}, {**shape, "pad": "a" * (low + 1)}


def _refusal(body: dict[str, Any]) -> str | None:
    try:
        ChatCompletionRequest.model_validate(body)
    except ValidationError as exc:
        return summarize_validation_error(exc, body)
    return None


_HI = [{"role": "user", "content": "u"}]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field", "shape", "limit"),
    [
        ("thinking", {"type": "enabled", "budget_tokens": 1024}, MAX_OPTION_CHARS),
        ("tool_choice", {"type": "function", "function": {"name": "f"}}, MAX_OPTION_CHARS),
        (
            "response_format",
            {"type": "json_schema", "json_schema": {"name": "n", "schema": {"type": "object"}}},
            MAX_RESPONSE_FORMAT_CHARS,
        ),
    ],
)
def test_an_option_is_taken_up_to_its_size_and_refused_past_it(field, shape, limit):
    """A route that does not take an option drops it, and the request holds it while served."""
    at_limit, over = _padded(shape, limit)

    assert _refusal({"model": "m", "messages": _HI, field: at_limit}) is None
    assert _refusal({"model": "m", "messages": _HI, field: over}) == (
        f"{field}: Value should take at most {limit} characters as JSON"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        (
            {"reasoning_effort": "x" * (MAX_EFFORT_CHARS + 1)},
            f"reasoning_effort: String should have at most {MAX_EFFORT_CHARS} characters",
        ),
        (
            {"stop": "x" * (MAX_STOP_CHARS + 1)},
            f"stop: A stop sequence should have at most {MAX_STOP_CHARS} characters",
        ),
        (
            {"stop": ["\n", "x" * (MAX_STOP_CHARS + 1)]},
            f"stop: A stop sequence should have at most {MAX_STOP_CHARS} characters",
        ),
        (
            {"tool_choice": "x" * MAX_OPTION_CHARS},
            f"tool_choice: Value should take at most {MAX_OPTION_CHARS} characters as JSON",
        ),
        (
            {"thinking": "x" * MAX_OPTION_CHARS},
            f"thinking: Value should take at most {MAX_OPTION_CHARS} characters as JSON",
        ),
        (
            {"thinking": {"type": "enabled", "pad": [0] * MAX_OPTION_CHARS}},
            f"thinking: Value should take at most {MAX_OPTION_CHARS} characters as JSON",
        ),
    ],
)
def test_an_option_past_its_bound_is_refused_naming_it(fields, refusal):
    assert _refusal({"model": "m", "messages": _HI, **fields}) == refusal


@pytest.mark.unit
def test_options_at_their_bounds_are_taken_as_sent():
    request = ChatCompletionRequest.model_validate(
        {
            "model": "m",
            "messages": _HI,
            "reasoning_effort": "x" * MAX_EFFORT_CHARS,
            "stop": ["\n", "x" * MAX_STOP_CHARS],
            "tool_choice": "required",
            "thinking": {"type": "disabled", "clear_thinking": False},
        }
    )

    assert request.reasoning_effort == "x" * MAX_EFFORT_CHARS
    assert request.stop == ["\n", "x" * MAX_STOP_CHARS]
    assert request.tool_choice == "required"
    assert request.thinking == {"type": "disabled", "clear_thinking": False}


@pytest.mark.unit
def test_model_list_schema_roundtrip():
    data = {
        "object": "list",
        "data": [
            {
                "id": "m",
                "name": "M",
                "object": "model",
                "created": 1,
                "owned_by": "p",
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "quantization": "bf16",
                "context_length": 1,
                "max_output_length": 1,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_sampling_parameters": ["temperature"],
                "supported_features": ["tools"],
            }
        ],
    }
    obj = ModelList.model_validate(data)
    assert obj.object == "list"
    assert obj.data[0].id == "m"


@pytest.mark.unit
def test_update_user_request_accepts_pro_role():
    """The admin update-user schema must accept the 'pro' role added in Task 1."""
    # Should not raise for any valid role value
    UpdateUserRequest(role="pro")
    UpdateUserRequest(role="free")
    UpdateUserRequest(role="internal")
    UpdateUserRequest(role="admin")
    UpdateUserRequest(role=None)


@pytest.mark.unit
def test_update_user_request_rejects_invalid_role():
    """UpdateUserRequest must reject unknown role strings."""
    with pytest.raises(ValidationError):
        UpdateUserRequest(role="superuser")


_QUOTA = {
    "scope": "key",
    "window": "month",
    "quota_usd": 20.0,
    "spent_usd": 5.0,
    "remaining_usd": 15.0,
    "reset_at": "2026-12-01T00:00:00+00:00",
}


def _completion(usage: dict) -> dict:
    return {
        "id": "c",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "x"}}],
        "usage": usage,
    }


@pytest.mark.unit
def test_usage_keeps_the_charge_and_quota_after_the_token_counts():
    tokens = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    response = ChatCompletionResponse.model_validate(
        _completion({"cost_usd": 0.001, "quota": _QUOTA, **tokens})
    )

    usage = response.model_dump(mode="json", exclude_none=True)["usage"]

    assert usage == {**tokens, "cost_usd": 0.001, "quota": _QUOTA}
    assert list(usage) == [*tokens, "cost_usd", "quota"]


@pytest.mark.unit
def test_usage_without_a_charge_or_quota_serializes_without_nulls():
    tokens = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}

    # Not even without exclude_none: a USD ledger's usage states no native amount.
    usage = ChatCompletionResponse.model_validate(_completion(tokens)).model_dump(mode="json")

    assert not {"cost_usd", "cost", "currency", "quota"} & set(usage["usage"])


@pytest.mark.unit
def test_a_native_ledgers_quota_keeps_its_exact_amounts_and_currency():
    native = {**_QUOTA, "quota": 144.0, "spent": 36.0, "remaining": 108.0, "currency": "CNY"}
    tokens = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    response = ChatCompletionResponse.model_validate(
        _completion(
            {**tokens, "cost_usd": 0.001, "cost": 0.0072, "currency": "CNY", "quota": native}
        )
    )

    usage = response.model_dump(mode="json")["usage"]

    assert usage["quota"] == native
    assert (usage["cost"], usage["currency"]) == (0.0072, "CNY")
