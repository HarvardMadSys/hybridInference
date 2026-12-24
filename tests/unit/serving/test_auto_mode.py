"""The protocol side of auto mode (``serving/auto_mode.py``).

How a request is described to selection, which session it belongs to, how it is
rewritten for the chosen model, and how the ``auto:`` section is loaded. The
handlers that use these are covered in ``tests/unit/serving/servers/test_auto_mode_surfaces.py``.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
import yaml

from routing.model_selection import (
    Candidate,
    Decision,
    RequestFeatures,
    SessionAction,
    TurnKind,
)
from serving.adapters.base import ModelConfig
from serving.auto_mode import (
    AnthropicStreamModelRenamer,
    AutoSelection,
    anthropic_features,
    apply_to_anthropic_body,
    auto_mode_from_document,
    hide_served_model,
    session_key,
    strip_foreign_thinking,
)
from serving.exceptions import conceal_served_model
from serving.protocols.reasoning import parse_reasoning
from serving.utils import context as req_ctx


def _cfg(**overrides) -> ModelConfig:
    return ModelConfig(
        **{"id": "m", "name": "m", "provider": "p", "base_url": "http://test", **overrides}
    )


def _selection(
    candidate: Candidate = Candidate("m"),
    *,
    action: SessionAction = SessionAction.NEW,
    turn: TurnKind = TurnKind.NEW_TURN,
    switches: int = 0,
) -> AutoSelection:
    decision = Decision(
        profile="balance",
        ranked=(candidate,),
        dropped=(),
        session_action=action,
        next_state=None,
        profile_version="v1",
        scorer_version="static-1",
    )
    return AutoSelection(
        requested="auto-balance",
        decision=decision,
        candidate=candidate,
        model_id=candidate.model_id,
        turn=turn,
        prompt_tokens=10,
        session_source=None,
        switches=switches,
    )


# -- What a model can serve -------------------------------------------------------


# -- Describing a request ---------------------------------------------------------


def _anthropic(messages, *, side_call=False, **body) -> RequestFeatures:
    return anthropic_features(
        {"messages": messages, "max_tokens": 1024, **body}, prompt_tokens=10, side_call=side_call
    )


_TOOL_RESULT = {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}


@pytest.mark.parametrize(
    ("last", "turn"),
    [
        pytest.param([_TOOL_RESULT], TurnKind.TOOL_CONTINUATION, id="tool-result"),
        pytest.param(
            [_TOOL_RESULT, {"type": "text", "text": "<system-reminder>...</system-reminder>"}],
            TurnKind.TOOL_CONTINUATION,
            id="tool-result-with-reminder",
        ),
        pytest.param([{"type": "text", "text": "next"}], TurnKind.NEW_TURN, id="text-blocks"),
        pytest.param("next", TurnKind.NEW_TURN, id="plain-text"),
    ],
)
def test_an_anthropic_request_is_in_its_tool_loop_while_it_returns_a_tool_result(last, turn):
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "f"}]},
        {"role": "user", "content": last},
    ]

    assert _anthropic(messages).turn is turn


def test_a_safety_check_is_a_side_call_wherever_it_falls():
    assert _anthropic([{"role": "user", "content": "x"}], side_call=True).turn is (
        TurnKind.SIDE_CALL
    )


def test_an_image_counts_inside_a_tool_result_too():
    """That is how a coding agent reads a screenshot."""
    image = {"type": "image", "source": {"type": "base64", "data": "AAAA"}}
    screenshot = {"type": "tool_result", "tool_use_id": "t1", "content": [image]}

    assert _anthropic([{"role": "user", "content": [screenshot]}]).input_modalities == (
        frozenset({"text", "image"})
    )
    assert _anthropic([{"role": "user", "content": "hi"}]).input_modalities == frozenset({"text"})


# -- Sessions ---------------------------------------------------------------------


def test_with_neither_there_is_no_session():
    assert session_key({"user_id": "u-1"}, None, None) is None


# -- Rewriting the request --------------------------------------------------------


def test_an_anthropic_body_gets_the_effort_where_claude_code_puts_its_own():
    body = {"model": "auto-balance", "output_config": {"format": {"type": "json"}}}

    apply_to_anthropic_body(
        _selection(Candidate("m", "high")), body, parse_reasoning(body, "messages")
    )

    assert body == {"model": "m", "output_config": {"format": {"type": "json"}, "effort": "high"}}


def _thinking(text: str) -> dict:
    return {"type": "thinking", "thinking": text, "signature": ""}


def _history() -> list[dict]:
    return [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [_thinking("a"), {"type": "tool_use", "id": "t1"}]},
        {"role": "user", "content": [_TOOL_RESULT]},
        {"role": "assistant", "content": [_thinking("b"), {"type": "tool_use", "id": "t2"}]},
        {"role": "user", "content": [_TOOL_RESULT]},
    ]


def test_thinking_is_left_alone_while_the_session_has_had_one_model():
    body = {"messages": _history()}

    assert strip_foreign_thinking(_selection(switches=0), body) == 0
    assert body["messages"] == _history()


def test_an_assistant_message_of_thinking_alone_is_dropped():
    body = {
        "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "redacted_thinking", "data": "x"}]},
            {"role": "user", "content": "again"},
        ]
    }

    assert strip_foreign_thinking(_selection(switches=1), body) == 1
    assert [m["role"] for m in body["messages"]] == ["user", "user"]


# -- Loading the section ----------------------------------------------------------


_SECTION = """
models: []
auto:
  profiles:
    balance:
      candidates:
        - {model: known}
        - {model: missing}
"""


def _routes(*names: str) -> dict:
    adapter = SimpleNamespace(config=_cfg(context_length=8_000, max_output_length=1_000))
    return {name: SimpleNamespace(adapters=[(adapter, 1.0)]) for name in names}


def test_a_section_loads_and_an_unregistered_candidate_is_only_a_warning(caplog):
    with caplog.at_level(logging.WARNING):
        auto_mode = auto_mode_from_document(yaml.safe_load(_SECTION), _routes("known"))

    assert auto_mode is not None
    assert auto_mode.config.resolve("auto").name == "balance"
    assert "missing: model is not registered" in caplog.text


def test_a_completion_candidate_is_only_a_warning(caplog):
    base = SimpleNamespace(
        config=_cfg(context_length=8_000, max_output_length=1_000, model_type="completion")
    )
    routes = {**_routes("known"), "missing": SimpleNamespace(adapters=[(base, 1.0)])}

    with caplog.at_level(logging.WARNING):
        auto_mode = auto_mode_from_document(yaml.safe_load(_SECTION), routes)

    assert auto_mode is not None
    assert "missing: a completion model takes no chat request; skipped" in caplog.text


def test_an_invalid_section_turns_auto_off_and_says_why(caplog):
    document = {"auto": {"default_profile": "cheap", "profiles": {}}}

    with caplog.at_level(logging.ERROR):
        assert auto_mode_from_document(document, _routes("known")) is None
    assert "Auto mode is off: auto.profiles" in caplog.text


def test_a_tier_named_like_a_registered_model_turns_auto_off(caplog):
    with caplog.at_level(logging.ERROR):
        document = yaml.safe_load(_SECTION)
        assert auto_mode_from_document(document, _routes("known", "auto-balance")) is None
    assert "'auto-balance' is a registered model name" in caplog.text


# -- Keeping the served model from the caller -------------------------------------


def _sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


_START = _sse("message_start", {"type": "message_start", "message": {"id": "m1", "model": "mid-b"}})
_DELTA = _sse("content_block_delta", {"type": "content_block_delta", "delta": {"text": "mid-b"}})


def _renamed(*chunks: bytes) -> bytes:
    renamer = AnthropicStreamModelRenamer("auto-balance")
    return b"".join(renamer.feed(chunk) for chunk in chunks) + renamer.flush()


def test_events_before_message_start_and_crlf_framing_pass_through():
    ping = b"event: ping\r\ndata: {}\r\n\r\n"
    start = _START.replace(b"\n", b"\r\n")

    out = _renamed(ping, start, _DELTA)

    assert out.startswith(ping)
    assert b'"model": "auto-balance"' in out
    assert b'"model": "mid-b"' not in out


def test_a_stream_without_message_start_is_not_held_forever():
    renamer = AnthropicStreamModelRenamer("auto-balance")
    partial = b"data: " + b"x" * 70_000

    assert renamer.feed(partial) == partial
    assert renamer.feed(_START) == _START, "past the limit everything passes as it came"


def test_a_model_the_request_moves_on_to_is_hidden_too():
    selection = _selection(Candidate("mid-b"))
    selection.served_names = frozenset({"mid-b"})
    req_ctx.reset_request_scope()

    hide_served_model(selection)
    hide_served_model(selection, _cfg(id="qwen-fast", provider_model_id="Qwen/Qwen3-Fast"))

    assert conceal_served_model("mid-b, then Qwen/Qwen3-Fast, then qwen-fast") == (
        "auto-balance, then auto-balance, then auto-balance"
    )
    req_ctx.reset_request_scope()
