"""A prompt variant's change to the shadow's prompt, on each API's body (``experiments.prompts``).

Each API keeps the system prompt and the last user message in its own place;
the change adds text there, at the start or the end, and leaves everything
else, and the body it was given, as it was. The last user message is the last
one a person wrote on every API, so a run of tool calls leaves the change where
it was. A request with no place for the change is refused
(``PromptNotEditable``), so its sample is declined instead of running with half
of the change.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from serving.config.experiments import EngineTarget, PromptEdit, PromptVariant
from serving.experiments.prompts import (
    SEPARATOR,
    PromptNotEditable,
    change_messages,
    change_prompt,
)

TARGET = EngineTarget(mode="route", model="m", route_id="r")
CONCISE = "Be concise."


def _change(
    system: str | None = None,
    user: str | None = None,
    *,
    at: str = "end",
) -> PromptVariant:
    return PromptVariant(
        TARGET,
        system=None if system is None else PromptEdit(at=at, text=system),
        user=None if user is None else PromptEdit(at=at, text=user),
    )


def _unchanged(surface: str, body: dict[str, Any], change: PromptVariant) -> dict[str, Any]:
    """The changed body, having checked that *body* itself was left as it was."""
    before = copy.deepcopy(body)
    changed = change_prompt(surface, body, change)
    assert body == before
    return changed


# -- chat, and /completion ----------------------------------------------------


def test_the_last_user_message_gets_the_text_at_its_end_or_start():
    body = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "First"},
            {"role": "assistant", "content": "Answer"},
            {"role": "user", "content": "Second"},
        ],
        "temperature": 0.2,
    }

    end = _unchanged("chat", body, _change(user=CONCISE))
    start = _unchanged("chat", body, _change(user=CONCISE, at="start"))

    assert end["messages"][2] == {"role": "user", "content": f"Second{SEPARATOR}{CONCISE}"}
    assert start["messages"][2] == {"role": "user", "content": f"{CONCISE}{SEPARATOR}Second"}
    # Only that message changes; the rest of the body is the user's.
    assert end["messages"][:2] == body["messages"][:2]
    assert end["temperature"] == 0.2 and end["model"] == "m"


def test_content_made_of_parts_gets_a_text_part_of_its_own():
    image = {"type": "image_url", "image_url": {"url": "https://img.example/a.png"}}
    body = {"messages": [{"role": "user", "content": [image, {"type": "text", "text": "What?"}]}]}

    end = _unchanged("chat", body, _change(user=CONCISE))
    start = _unchanged("chat", body, _change(user=CONCISE, at="start"))

    assert end["messages"][0]["content"] == [
        image,
        {"type": "text", "text": "What?"},
        {"type": "text", "text": CONCISE},
    ]
    assert start["messages"][0]["content"][0] == {"type": "text", "text": CONCISE}


def test_the_system_prompt_is_the_leading_system_and_developer_messages():
    body = {
        "messages": [
            {"role": "system", "content": "You are helpful."},
            {"role": "developer", "content": "Use tools."},
            {"role": "user", "content": "Hi"},
        ]
    }

    end = _unchanged("chat", body, _change(system=CONCISE))
    start = _unchanged("chat", body, _change(system=CONCISE, at="start"))

    # The end of the system prompt is the end of its last message, its start
    # the start of its first.
    assert [m["content"] for m in end["messages"]] == [
        "You are helpful.",
        f"Use tools.{SEPARATOR}{CONCISE}",
        "Hi",
    ]
    assert [m["content"] for m in start["messages"]] == [
        f"{CONCISE}{SEPARATOR}You are helpful.",
        "Use tools.",
        "Hi",
    ]


@pytest.mark.parametrize("at", ["start", "end"])
def test_a_request_without_a_system_prompt_gets_one(at):
    body = {"messages": [{"role": "user", "content": "Hi"}, {"role": "system", "content": "Late"}]}

    changed = _unchanged("chat", body, _change(system=CONCISE, at=at))

    # A system message later in the conversation is not the system prompt.
    assert changed["messages"] == [
        {"role": "system", "content": CONCISE},
        {"role": "user", "content": "Hi"},
        {"role": "system", "content": "Late"},
    ]


def test_both_parts_change_together():
    body = {"messages": [{"role": "system", "content": "Sys"}, {"role": "user", "content": "Hi"}]}

    changed = _unchanged("completions", body, _change(system="Formal.", user=CONCISE))

    assert changed["messages"] == [
        {"role": "system", "content": f"Sys{SEPARATOR}Formal."},
        {"role": "user", "content": f"Hi{SEPARATOR}{CONCISE}"},
    ]


def test_an_empty_part_becomes_the_text():
    body = {"messages": [{"role": "system", "content": ""}, {"role": "user", "content": ""}]}

    changed = _unchanged("chat", body, _change(system="Sys", user=CONCISE))

    assert [m["content"] for m in changed["messages"]] == ["Sys", CONCISE]


def test_a_legacy_prompt_is_changed_as_the_user_message_it_is_served_as():
    messages = [{"role": "user", "content": "Once upon a time"}]

    changed = change_messages(messages, _change(user=CONCISE))

    assert changed == [{"role": "user", "content": f"Once upon a time{SEPARATOR}{CONCISE}"}]
    assert messages == [{"role": "user", "content": "Once upon a time"}]


@pytest.mark.parametrize(
    ("body", "change"),
    [
        pytest.param(
            {"messages": [{"role": "system", "content": "Sys"}]},
            _change(user=CONCISE),
            id="no user message",
        ),
        pytest.param(
            {"messages": [{"role": "user", "content": None}]},
            _change(user=CONCISE),
            id="user message without content",
        ),
        pytest.param(
            {
                "messages": [
                    {"role": "system", "content": {"x": 1}},
                    {"role": "user", "content": ""},
                ]
            },
            _change(system=CONCISE),
            id="system message of an unknown shape",
        ),
        pytest.param({"prompt": "Hi"}, _change(user=CONCISE), id="no messages"),
        pytest.param({"messages": "Hi"}, _change(system=CONCISE), id="messages as text"),
    ],
)
def test_a_chat_request_without_a_place_for_the_change_is_refused(body, change):
    with pytest.raises(PromptNotEditable):
        change_prompt("chat", body, change)


def test_a_body_that_is_not_an_object_is_refused():
    with pytest.raises(PromptNotEditable):
        change_prompt("chat", ["not", "an", "object"], _change(user=CONCISE))


# -- Responses ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("instructions", "expected"),
    [(None, CONCISE), ("", CONCISE), ("Be kind.", f"Be kind.{SEPARATOR}{CONCISE}")],
)
def test_the_responses_system_prompt_is_its_instructions(instructions, expected):
    body: dict[str, Any] = {"model": "m", "input": "Hi"}
    if instructions is not None:
        body["instructions"] = instructions

    changed = _unchanged("responses", body, _change(system=CONCISE))

    assert changed["instructions"] == expected
    assert changed["input"] == "Hi"


def test_a_responses_input_of_text_is_the_user_message():
    changed = _unchanged("responses", {"input": "Hi"}, _change(user=CONCISE, at="start"))

    assert changed["input"] == f"{CONCISE}{SEPARATOR}Hi"


def test_a_responses_input_of_items_changes_its_last_user_message():
    body = {
        "input": [
            {"role": "user", "content": "First"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Q"}]},
            {"type": "function_call_output", "call_id": "c1", "output": "42"},
        ]
    }

    changed = _unchanged("responses", body, _change(user=CONCISE))

    assert changed["input"][0] == body["input"][0]
    assert changed["input"][2]["content"] == [
        {"type": "input_text", "text": "Q"},
        {"type": "input_text", "text": CONCISE},
    ]
    assert changed["input"][3] == body["input"][3]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            {"input": [{"type": "function_call_output", "call_id": "c", "output": "1"}]},
            id="only a tool output",
        ),
        pytest.param({"instructions": "Sys"}, id="no input"),
        pytest.param({"input": [{"role": "user", "content": 7}]}, id="content of no shape"),
    ],
)
def test_a_responses_request_without_a_user_message_is_refused(body):
    with pytest.raises(PromptNotEditable):
        change_prompt("responses", body, _change(user=CONCISE))


def test_responses_instructions_of_no_known_shape_are_refused():
    with pytest.raises(PromptNotEditable):
        change_prompt("responses", {"input": "Hi", "instructions": ["x"]}, _change(system="S"))


# -- Messages -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("system", "expected"),
    [
        (None, CONCISE),
        ("Be kind.", f"Be kind.{SEPARATOR}{CONCISE}"),
        (
            [{"type": "text", "text": "Be kind.", "cache_control": {"type": "ephemeral"}}],
            [
                {"type": "text", "text": "Be kind.", "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": CONCISE},
            ],
        ),
    ],
)
def test_the_messages_system_prompt_is_its_system(system, expected):
    body: dict[str, Any] = {"messages": [{"role": "user", "content": "Hi"}], "max_tokens": 64}
    if system is not None:
        body["system"] = system

    changed = _unchanged("messages", body, _change(system=CONCISE))

    assert changed["system"] == expected
    assert changed["messages"] == body["messages"]


def test_text_at_the_start_of_a_user_turn_follows_its_tool_results():
    result = {"type": "tool_result", "tool_use_id": "t1", "content": "42"}
    body = {
        "messages": [
            {"role": "user", "content": "Compute"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "f"}]},
            {"role": "user", "content": [result, {"type": "text", "text": "Explain"}]},
        ]
    }

    start = _unchanged("messages", body, _change(user=CONCISE, at="start"))
    end = _unchanged("messages", body, _change(user=CONCISE))

    # Text beside the answers makes the turn a person's, so it is the last
    # user message; the answers to tool calls must lead the turn that carries them.
    assert start["messages"][2]["content"] == [
        result,
        {"type": "text", "text": CONCISE},
        {"type": "text", "text": "Explain"},
    ]
    assert end["messages"][2]["content"][-1] == {"type": "text", "text": CONCISE}
    assert start["messages"][0] == {"role": "user", "content": "Compute"}


def test_a_messages_turn_of_text_is_joined():
    body = {"messages": [{"role": "user", "content": "Hi"}]}

    changed = _unchanged("messages", body, _change(user=CONCISE))

    assert changed["messages"] == [{"role": "user", "content": f"Hi{SEPARATOR}{CONCISE}"}]


@pytest.mark.parametrize(
    ("body", "change"),
    [
        pytest.param(
            {"messages": [{"role": "assistant", "content": "Hi"}]},
            _change(user=CONCISE),
            id="no user turn",
        ),
        pytest.param({"system": "S"}, _change(user=CONCISE), id="no messages"),
        pytest.param(
            {
                "messages": [
                    {
                        "role": "assistant",
                        "content": [{"type": "tool_use", "id": "t", "name": "f"}],
                    },
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t"}]},
                ]
            },
            _change(user=CONCISE),
            id="only answers to tool calls",
        ),
        pytest.param(
            {"messages": [{"role": "user", "content": "Hi"}], "system": 7},
            _change(system=CONCISE),
            id="system of no known shape",
        ),
    ],
)
def test_a_messages_request_without_a_place_for_the_change_is_refused(body, change):
    with pytest.raises(PromptNotEditable):
        change_prompt("messages", body, change)


def test_a_messages_turn_keeps_its_cache_breakpoint_ahead_of_the_change():
    marked = {"type": "text", "text": "Find it", "cache_control": {"type": "ephemeral"}}
    body = {
        "messages": [
            {"role": "user", "content": [marked]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "f"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1"}]},
        ]
    }

    changed = _unchanged("messages", body, _change(user=CONCISE))

    # The added block follows the breakpoint; nothing moves it onto the change.
    assert changed["messages"][0]["content"] == [marked, {"type": "text", "text": CONCISE}]
    assert changed["messages"][1:] == body["messages"][1:]


# -- every API: the last message a person wrote --------------------------------

SURFACES = ["chat", "responses", "messages"]


def _tool_loop(surface: str, rounds: int) -> dict[str, Any]:
    """A request that asked "Find it", then made *rounds* tool calls, in *surface*'s shape."""
    items: list[dict[str, Any]] = [{"role": "user", "content": "Find it"}]
    for n in range(rounds):
        if surface == "chat":
            call = {"id": f"c{n}", "type": "function", "function": {"name": "f"}}
            items += [
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": f"c{n}", "content": str(n)},
            ]
        elif surface == "responses":
            items += [
                {"type": "function_call", "call_id": f"c{n}", "name": "f", "arguments": "{}"},
                {"type": "function_call_output", "call_id": f"c{n}", "output": str(n)},
            ]
        else:
            items += [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": f"t{n}", "name": "f"}],
                },
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{n}"}]},
            ]
    return {"input": items} if surface == "responses" else {"messages": items}


def _items(surface: str, body: dict[str, Any]) -> list[Any]:
    return body["input"] if surface == "responses" else body["messages"]


@pytest.mark.parametrize("at", ["start", "end"])
@pytest.mark.parametrize("surface", SURFACES)
def test_a_run_of_tool_calls_leaves_the_change_on_the_message_that_started_it(surface, at):
    first = _unchanged(surface, _tool_loop(surface, 0), _change(user=CONCISE, at=at))
    person = _items(surface, first)[0]
    assert person["content"] == (
        f"{CONCISE}{SEPARATOR}Find it" if at == "start" else f"Find it{SEPARATOR}{CONCISE}"
    )

    for rounds in (1, 2):
        body = _tool_loop(surface, rounds)
        changed = _unchanged(surface, body, _change(user=CONCISE, at=at))

        # Every request of the run carries the change alike, on the person's
        # message, and the answers to the tool calls are left as they came.
        assert _items(surface, changed)[0] == person
        assert _items(surface, changed)[1:] == _items(surface, body)[1:]


@pytest.mark.parametrize("surface", SURFACES)
def test_the_next_message_a_person_writes_takes_the_change_over(surface):
    items = [
        *_items(surface, _tool_loop(surface, 1)),
        {"role": "assistant", "content": "Found it"},
        {"role": "user", "content": "Again"},
    ]
    body = {"input": items} if surface == "responses" else {"messages": items}

    changed = _items(surface, _unchanged(surface, body, _change(user=CONCISE)))

    assert changed[-1] == {"role": "user", "content": f"Again{SEPARATOR}{CONCISE}"}
    assert changed[:-1] == items[:-1]
