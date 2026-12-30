"""A refused request's api_logs row keeps a bounded summary (serving/storage/bounded_log.py)."""

from __future__ import annotations

import copy
import json
import re
import tracemalloc
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from serving.storage import bounded_log
from serving.storage.bounded_log import (
    LOGGED_CONTENT_MAX_CHARS,
    LOGGED_ERROR_MAX_CHARS,
    LOGGED_FIELDS_MAX_CHARS,
    LOGGED_MODEL_ID_MAX_CHARS,
    REJECTED_LOG_MAX_CHARS,
    bound_log_payload,
    bound_payload_leftovers,
    bounded_json,
    elide_middle,
    json_size_within,
    served_chat_body,
    without_logprobs,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The failed-request alerter's exclusion for not-found rows
#: (``error NOT ILIKE 'Model ''%'' not found'``), as a regex.
_NOT_FOUND = re.compile(r"Model '.*' not found", re.DOTALL | re.IGNORECASE)

# The "bounded by the budget, not the input" tests count the work done instead
# of timing it: a wall-clock bound fails on a loaded CI runner (0.59s against
# 0.5s once, on a walk that takes 0.03s on an idle machine).


def _messages(count: int, size: int) -> list[dict[str, Any]]:
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"{i}:" + "x" * size}
        for i in range(count)
    ]


def test_small_fields_survive_a_large_leading_field() -> None:
    body = {"system": "s" * 100_000, "messages": _messages(50, 1000), "model": "m", "stream": True}
    copied, cut = bounded_json(body, 2048)
    assert cut is True
    assert copied["model"] == "m"
    assert copied["stream"] is True


def test_nesting_is_followed_only_so_deep() -> None:
    deep: Any = "leaf"
    for _ in range(200):
        deep = [deep]
    copied, cut = bounded_json(deep)
    assert cut is True
    depth = 0
    while isinstance(copied, list):
        copied = copied[0]
        depth += 1
    assert 16 <= depth <= 40
    assert copied == "…"


def test_values_that_are_not_json_are_never_stringified() -> None:
    class Huge:
        def __str__(self) -> str:  # pragma: no cover - must not be called
            raise AssertionError("stringified")

    copied, cut = bounded_json({"blob": b"\x00" * 10, "obj": Huge()})
    assert copied == {"blob": "<bytes>", "obj": "<Huge>"}
    assert cut is True


def test_elision_keeps_both_ends() -> None:
    error = "Model '" + "z" * 100_000 + "' not found"
    elided = elide_middle(error, LOGGED_ERROR_MAX_CHARS)
    assert len(elided) == LOGGED_ERROR_MAX_CHARS
    assert elided.startswith("Model 'zzz")
    assert elided.endswith("zzz' not found")
    assert _NOT_FOUND.fullmatch(elided)
    assert elide_middle("short", 10) == "short"


def _row(status: int) -> dict[str, Any]:
    model = "m" * 50_000
    messages = _messages(400, 2000)
    return {
        "request_id": "r1",
        "model_id": model,
        "provider": "router",
        "prompt": messages,
        "response": None,
        "usage": None,
        "latency_ms": 1,
        "status_code": status,
        "error": f"Model '{model}' not found",
        "params": {"stream": False, "tools": [{"name": "t", "description": "d" * 200_000}]},
        "metadata": {"user_id": "u1"},
        "pricing": None,
        "request_payload": {"model": model, "messages": messages, "max_tokens": 10},
    }


def test_a_refused_row_is_stored_as_a_bounded_summary() -> None:
    row = _row(404)
    original = copy.deepcopy(row)

    stored = bound_log_payload(row)

    assert stored["prompt"][0] == row["prompt"][0]
    assert stored["prompt"][-1]["content"].startswith(row["prompt"][-1]["content"][:100])
    assert len(repr(stored["prompt"])) < 2 * REJECTED_LOG_MAX_CHARS
    # The prompt column holds the messages, so the body leaves them out.
    assert "messages" not in stored["request_payload"]
    assert stored["request_payload"]["max_tokens"] == 10
    assert len(repr(stored["params"]["tools"])) < 2 * REJECTED_LOG_MAX_CHARS
    assert stored["params"]["stream"] is False
    assert len(stored["model_id"]) == LOGGED_MODEL_ID_MAX_CHARS
    assert len(stored["error"]) == LOGGED_ERROR_MAX_CHARS
    # Still excluded from failed-request alerts as a not-found row.
    assert _NOT_FOUND.fullmatch(stored["error"])
    assert stored["metadata"] == {"user_id": "u1", "payload_truncated": True}
    # The caller's dicts are untouched.
    assert row == original
    assert row["metadata"] == {"user_id": "u1"}


@pytest.mark.parametrize("status", [200, 499])
def test_rows_that_are_not_refusals_are_stored_whole(status: int) -> None:
    row = _row(status)
    assert bound_log_payload(row) is row


# --- every other row: the conversation kept, the rest bounded -----------------
#
# A served request is billed for its conversation, which is what the stored
# prompts are read for. Any other field it sent is not: the gateway ignores a
# field no request schema declares, so a cheap request could carry an ignored
# 32 MiB field into its row.


def _served(status: int = 200, **payload: Any) -> dict[str, Any]:
    messages = [{"role": "user", "content": "hi"}]
    return {
        "request_id": "r1",
        "model_id": "m",
        "provider": "p",
        "prompt": messages,
        "response": {"id": "x"},
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        "latency_ms": 1,
        "status_code": status,
        "params": {"stream": False},
        "metadata": {"user_id": "u1"},
        "pricing": None,
        "request_payload": {"model": "m", "messages": messages, "max_tokens": 1, **payload},
    }


@pytest.mark.parametrize("status", [200, 499])
def test_an_ignored_large_field_is_not_stored(status: int) -> None:
    row = _served(status, pad="p" * (32 * 1024 * 1024), user="alice", n=1)
    original_payload = dict(row["request_payload"])

    stored = bound_log_payload(row)

    body = stored["request_payload"]
    assert "pad" not in body
    # Every other field is kept whole, in the order it was sent.
    assert list(body) == ["model", "messages", "max_tokens", "user", "n"]
    assert body["messages"] is row["request_payload"]["messages"]
    assert stored["prompt"] is row["prompt"]
    assert stored["metadata"] == {"user_id": "u1", "payload_truncated": True}
    assert row["request_payload"] == original_payload
    assert row["metadata"] == {"user_id": "u1"}


@pytest.mark.parametrize(
    "number",
    [10**3999, -(10**3999), 1e300, 1e-300],
    ids=["integer", "negative integer", "large float", "small float"],
)
def test_a_long_number_counts_the_characters_the_database_writes(number: float) -> None:
    written = len(format(Decimal(repr(number)), "f"))
    numbers = [number] * (2 * REJECTED_LOG_MAX_CHARS // written)

    refused = bound_log_payload({**_row(404), "request_payload": {"seed": 7, "pad": numbers}})
    body = refused["request_payload"]
    kept = [item for item in body["pad"] if item != "…"]
    assert body["seed"] == 7
    assert set(kept) == {number}
    assert len(kept) * written < 1.01 * REJECTED_LOG_MAX_CHARS
    assert refused["metadata"]["payload_truncated"] is True

    served = bound_log_payload(_served(pad=numbers, n=1))
    assert list(served["request_payload"]) == ["model", "messages", "max_tokens", "n"]
    assert served["metadata"]["payload_truncated"] is True


def test_an_ordinary_number_counts_four_characters() -> None:
    numbers = [0, 1, -1, 0.7, -9.9e-7, 1e15, 1_766_000_000_000, 2**63 - 1, 2**64 - 1, True, None]
    # Two for the list, and a separator after each.
    assert json_size_within(numbers, 1000) == 2 + 5 * len(numbers)
    assert bounded_json(numbers, 2 + 10 * len(numbers)) == (numbers, False)


def test_fields_outside_the_conversation_share_one_budget_smallest_first() -> None:
    third = LOGGED_FIELDS_MAX_CHARS // 3
    row = _served(
        a="a" * third,
        b="b" * third,
        big="z" * LOGGED_FIELDS_MAX_CHARS,
        c="c" * third,
        tiny=True,
    )
    body = bound_log_payload(row)["request_payload"]
    # The small fields and the first two thirds fit; the third does not, and
    # a field is kept whole or not at all.
    assert set(body) == {"model", "messages", "max_tokens", "a", "b", "tiny"}
    assert body["a"] == row["request_payload"]["a"]


def test_a_real_conversation_is_stored_whole() -> None:
    # About 3.5 MiB of text, tools and a system prompt: under the bound.
    messages = _messages(700, 5000)
    tools = [{"name": f"t{i}", "description": "d" * 2000} for i in range(50)]
    row = _served(system="s" * 20_000, tools=tools)
    row["prompt"] = messages
    row["request_payload"]["messages"] = messages
    row["params"] = {"tools": tools}
    assert bound_log_payload(row) is row


def test_a_conversation_over_its_bound_is_summarized() -> None:
    messages = _messages(3, LOGGED_CONTENT_MAX_CHARS // 2)
    row = _served()
    row["prompt"] = messages
    row["request_payload"]["messages"] = messages

    stored = bound_log_payload(row)

    assert len(repr(stored["prompt"])) < 1.1 * LOGGED_CONTENT_MAX_CHARS
    assert stored["prompt"][0]["content"].startswith("0:")
    assert stored["prompt"][-1]["content"].startswith("2:")
    assert len(repr(stored["request_payload"])) < 1.1 * LOGGED_CONTENT_MAX_CHARS
    assert stored["request_payload"]["max_tokens"] == 1
    assert stored["metadata"]["payload_truncated"] is True


def test_a_large_ignored_key_is_dropped_too() -> None:
    row = _served()
    row["request_payload"]["k" * 100_000] = 1
    assert list(bound_log_payload(row)["request_payload"]) == ["model", "messages", "max_tokens"]


def test_a_body_with_countless_fields_keeps_the_first_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _served(**{f"f{i}": i for i in range(100_000)})
    measured = [0]
    measure = bounded_log.json_size_within

    def counted(value: Any, max_chars: int) -> int | None:
        measured[0] += 1
        return measure(value, max_chars)

    monkeypatch.setattr(bounded_log, "json_size_within", counted)
    body = bound_log_payload(row)["request_payload"]
    assert body["model"] == "m"
    assert 0 < len(body) < 1000
    # Sizing a field is the costly step: it stops after the first _MAX_FIELDS
    # fields outside the conversation, plus one for the conversation and one for
    # the prompt column, whatever the body holds.
    assert measured[0] <= bounded_log._MAX_FIELDS + 2


def test_measuring_long_text_reads_only_its_length() -> None:
    class Text(str):
        def __iter__(self) -> Iterator[str]:  # pragma: no cover - must not be called
            raise AssertionError("iterated")

    text = Text("s" * 50_000_000)
    tracemalloc.start()
    try:
        assert json_size_within(text, LOGGED_FIELDS_MAX_CHARS) is None
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # __iter__ catches a walk in Python; the allocation peak catches a copy or
    # an encoding made in C (json.dumps, .encode()), which would take 50 MB.
    assert peak < 1_000_000


def test_measuring_refuses_nesting_past_what_a_summary_follows() -> None:
    deep: Any = "leaf"
    for _ in range(5000):
        deep = [deep]
    assert json_size_within(deep, LOGGED_CONTENT_MAX_CHARS) is None
    assert json_size_within([[["x"]]], 100) == 2 + 1 + 2 + 1 + 2 + 1 + 3


def _nested(levels: int) -> Any:
    value: Any = "leaf"
    for _ in range(levels):
        value = [value]
    return value


def _sized_messages(row_overhead: int, over: int) -> list[dict[str, Any]]:
    """One message that takes the body's conversation *over* characters past its bound."""
    empty = json_size_within([{"role": "user", "content": ""}], LOGGED_CONTENT_MAX_CHARS)
    assert empty is not None
    size = LOGGED_CONTENT_MAX_CHARS - empty - row_overhead + over
    return [{"role": "user", "content": "x" * size}]


#: What a body's conversation counts beside its messages: the dict and the key.
_BODY_OVERHEAD = 2 + len("messages") + 4


@pytest.mark.parametrize(
    ("messages", "extra"),
    [
        pytest.param(_messages(3, 100), {}, id="small"),
        pytest.param([], {"system": "s"}, id="empty"),
        pytest.param("text", {}, id="text"),
        pytest.param(_sized_messages(_BODY_OVERHEAD, 0), {}, id="body-exactly-full"),
        pytest.param(_sized_messages(_BODY_OVERHEAD, 1), {}, id="body-one-over"),
        pytest.param(_sized_messages(0, 0), {}, id="prompt-exactly-full"),
        pytest.param(_sized_messages(0, 1), {}, id="prompt-one-over"),
        pytest.param(
            _sized_messages(_BODY_OVERHEAD, 0), {"system": ""}, id="other-field-tips-it-over"
        ),
        pytest.param(
            _sized_messages(_BODY_OVERHEAD + len("system") + 4 + 2, 0),
            {"system": ""},
            id="other-field-just-fits",
        ),
        pytest.param(_nested(31), {}, id="nested-as-deep-as-the-body-allows"),
        pytest.param(_nested(32), {}, id="nested-past-the-body-only"),
        pytest.param(_nested(33), {}, id="nested-past-both"),
        pytest.param(_messages(3, 100), {"pad": "p" * 100_000}, id="ignored-field"),
    ],
)
def test_a_body_sharing_the_prompt_is_cut_as_one_that_repeats_it(
    messages: Any, extra: dict[str, Any]
) -> None:
    """Sizing the shared messages once cuts what sizing each column does."""
    shared = _served(**extra)
    shared["prompt"] = shared["request_payload"]["messages"] = messages
    repeated = {
        **shared,
        "request_payload": {**shared["request_payload"], "messages": copy.copy(messages)},
    }
    if isinstance(messages, str):
        # copy.copy returns the same string; an equal one of its own is needed.
        repeated["request_payload"]["messages"] = "".join(list(messages))

    assert bound_log_payload(shared) == bound_log_payload(repeated)


def test_messages_the_two_columns_share_are_walked_once() -> None:
    class Counted(dict):
        walks = 0

        def items(self) -> Any:
            type(self).walks += 1
            return super().items()

    row = _served()
    row["prompt"] = row["request_payload"]["messages"] = [Counted(role="user", content="hi")]

    assert bound_log_payload(row) is row
    assert Counted.walks == 1


# --- what a stored body repeats of the prompt column -------------------------


def test_ignored_per_message_fields_are_bounded_once_deduplicated() -> None:
    residuals = [{"pad": "q" * 1_000_000}, {}]
    body, cut = bound_payload_leftovers(
        {"model": "m", "messages_extra": residuals}, prompt_stored=True
    )
    assert cut is True
    assert len(repr(body["messages_extra"])) < 1.1 * LOGGED_FIELDS_MAX_CHARS
    assert body["model"] == "m"


def test_messages_the_dedup_left_are_bounded_only_when_the_prompt_holds_them() -> None:
    messages = _messages(10, 20_000)
    bounded, cut = bound_payload_leftovers({"messages": messages}, prompt_stored=True)
    assert cut is True
    assert len(repr(bounded["messages"])) < 1.1 * LOGGED_FIELDS_MAX_CHARS

    kept, kept_cut = bound_payload_leftovers({"messages": messages}, prompt_stored=False)
    assert kept_cut is False
    assert kept["messages"] is messages


# --- what a served chat request holds for its row ----------------------------


_HI = [{"role": "user", "content": "hi"}]
#: The messages a chat request forwards: ``_HI`` as its request schema dumps it.
_HI_DUMPED = [
    {
        "role": "user",
        "content": "hi",
        "tool_call_id": None,
        "name": None,
        "reasoning_content": None,
        "tool_calls": None,
    }
]


@pytest.mark.parametrize("field", ["pad", "system", "prompt"])
def test_a_chat_body_lets_go_of_a_field_it_ignores_past_the_budget(field: str) -> None:
    """None of these is read by the chat surfaces: each shares the budget of fields."""
    body = {"model": "m", "messages": _HI, field: [0] * 100_000, "note": "kept"}

    held, cut = served_chat_body(body, messages=_HI_DUMPED, tools=None)

    assert held == {"model": "m", "note": "kept"}
    assert cut is True


def test_what_a_message_held_besides_is_kept_within_its_bound() -> None:
    small = {"role": "user", "content": "hi", "cache_control": {"type": "ephemeral"}}
    held, cut = served_chat_body(
        {"model": "m", "messages": [small]}, messages=_HI_DUMPED, tools=None
    )
    assert held == {"model": "m", "messages_extra": [{"cache_control": {"type": "ephemeral"}}]}
    assert cut is False

    padded = {"role": "user", "content": "hi", "pad": [0] * 100_000}
    held, cut = served_chat_body(
        {"model": "m", "messages": [padded]}, messages=_HI_DUMPED, tools=None
    )
    assert cut is True
    assert len(json.dumps(held["messages_extra"])) < 1.1 * LOGGED_FIELDS_MAX_CHARS


def test_a_chat_body_is_stored_as_the_row_would_have_stored_it() -> None:
    """Bounding it again when the row is logged changes nothing."""
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "hi", "x": "y" * 40_000}],
        "user": "u" * 30_000,
        "pad": "p" * 100_000,
    }
    held, cut = served_chat_body(body, messages=_HI_DUMPED, tools=None)
    assert cut is True
    assert set(held) == {"model", "messages_extra", "user"}

    row = _served()
    row["request_payload"] = held
    row["metadata"] = {"payload_truncated": True}
    assert bound_log_payload(row)["request_payload"] is held
    assert bound_payload_leftovers(held, prompt_stored=True) == (held, False)


def test_fields_past_the_most_a_chat_row_keeps_are_let_go() -> None:
    body = {"messages": _HI, **{f"f{i}": i for i in range(300)}}

    held, cut = served_chat_body(body, messages=_HI_DUMPED, tools=None)

    assert cut is True
    assert set(held) == {f"f{i}" for i in range(bounded_log._MAX_FIELDS)}


def _with_logprobs(tokens: int) -> dict[str, Any]:
    entry = {"token": "a", "logprob": -0.5, "bytes": [97]}
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "a" * tokens},
                "finish_reason": "length",
                "logprobs": {"content": [{**entry, "top_logprobs": [entry]}] * tokens},
            },
            {"index": 1, "message": {"role": "assistant", "content": ""}, "logprobs": None},
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": tokens, "total_tokens": tokens + 1},
    }


def test_a_batch_rows_answer_keeps_a_marker_for_its_logprobs() -> None:
    response = _with_logprobs(3)
    before = copy.deepcopy(response)

    kept = without_logprobs(response)

    assert kept["choices"][0]["logprobs"] == {"omitted": "logprobs", "tokens": 3}
    # Everything else is the answer's own, shared rather than copied ...
    assert kept["choices"][0]["message"] is response["choices"][0]["message"]
    assert kept["choices"][1] is response["choices"][1]
    assert kept["usage"] is response["usage"]
    # ... and the answer itself is left as it was.
    assert response == before


def test_an_answer_without_logprobs_is_kept_as_it_is() -> None:
    response = _with_logprobs(0)
    response["choices"][0]["logprobs"] = None
    assert without_logprobs(response) is response
    assert without_logprobs(None) is None
    assert without_logprobs({"error": "x"}) == {"error": "x"}


def test_logprobs_in_another_shape_are_left_out_without_a_count() -> None:
    response = {"choices": [{"index": 0, "logprobs": {"tokens": ["a"], "token_logprobs": [-1]}}]}
    assert without_logprobs(response)["choices"][0]["logprobs"] == {"omitted": "logprobs"}
