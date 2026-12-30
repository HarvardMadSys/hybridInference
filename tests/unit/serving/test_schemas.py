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
from serving.schemas import ChatCompletionRequest, ChatCompletionResponse, file_reference_index
from serving.schemas_admin import UpdateUserRequest
from serving.utils.errors import summarize_validation_error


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
def test_file_reference_index_reports_the_first_outer_part_without_recursion():
    image = {"type": "input_image", "file_id": "file-abc"}
    nested: dict[str, Any] = image
    for _ in range(2_000):
        nested = {"type": "tool_result", "content": [nested]}

    assert file_reference_index([{"type": "text", "text": "Read"}, nested, image]) == 1
    assert file_reference_index(nested) == 0


@pytest.mark.unit
def test_chat_completion_request_refuses_top_p_over_one():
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
