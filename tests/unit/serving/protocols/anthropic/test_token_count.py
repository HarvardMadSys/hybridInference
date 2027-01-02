"""Unit tests for ``serving.protocols.anthropic.token_count``."""

from __future__ import annotations

import ast
import pathlib
from typing import Any

import pytest

from serving.protocols.anthropic import token_count
from serving.protocols.anthropic.token_count import (
    _ESTIMATE_CHAR_CAP,
    COUNT_TOKENS_MAX_CHARS,
    _bounded_text_tokens,
    _count_request_tokens,
    _estimate_request_input_tokens,
    _shape_error,
    _text_block_problem,
    _unreadable_document_message,
)


def test_token_count_module_has_zero_forbidden_imports_and_zero_closures() -> None:
    """Protocol module must contain zero network/storage/routing imports and zero closures."""
    module_path = pathlib.Path(token_count.__file__).resolve()
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module)
    for forbidden in ("aiohttp", "httpx", "fastapi", "serving.storage", "routing", "sys"):
        assert not any(
            mod == forbidden or mod.startswith(f"{forbidden}.") for mod in imported_roots
        ), f"forbidden import in token_count.py: {imported_roots}"

    init_path = module_path.with_name("__init__.py")
    init_tree = ast.parse(init_path.read_text(encoding="utf-8"))
    assert len(init_tree.body) == 1 and isinstance(init_tree.body[0], ast.Expr)

    for fn in (
        _bounded_text_tokens,
        _estimate_request_input_tokens,
        _count_request_tokens,
        _text_block_problem,
        _shape_error,
        _unreadable_document_message,
    ):
        assert fn.__code__.co_freevars == ()


def test_bounded_text_tokens_switches_to_char_heuristic_above_cap() -> None:
    """Short strings use tokenizer estimation; strings past the cap use O(1) char heuristic."""
    assert _bounded_text_tokens("hello world") > 0
    huge = "a" * (_ESTIMATE_CHAR_CAP + 16)
    assert _bounded_text_tokens(huge) == len(huge) // 4


def test_estimate_request_input_tokens_folds_system_and_tools(monkeypatch) -> None:
    """Payload estimation folds system blocks and tool schemas through module estimator."""
    assert _estimate_request_input_tokens(None) == 0
    seen: dict[str, Any] = {}

    def _fake_bounded(messages: list[dict[str, Any]], *, extra_texts: tuple[str, ...] = ()) -> int:
        seen["messages"] = messages
        seen["extra_texts"] = extra_texts
        return 42

    monkeypatch.setattr(token_count, "estimate_prompt_tokens_bounded", _fake_bounded)
    payload = {
        "system": "Follow strict coding standards.",
        "messages": [{"role": "user", "content": "Explain the module."}],
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}],
    }
    assert _estimate_request_input_tokens(payload) == 42
    assert seen["messages"][0] == {"role": "system", "content": "Follow strict coding standards."}
    assert any("Read" in t for t in seen["extra_texts"])


def test_count_request_tokens_decodes_non_ascii_tool_arguments_and_respects_budget(
    monkeypatch,
) -> None:
    """count_tokens decodes escaped JSON tool arguments and passes COUNT_TOKENS_MAX_CHARS."""
    captured: dict[str, Any] = {}

    def _spy(
        messages: list[dict[str, Any]],
        *,
        max_chars: int = 0,
        extra_texts: tuple[str, ...] = (),
    ) -> int:
        captured["messages"] = messages
        captured["max_chars"] = max_chars
        captured["extra_texts"] = extra_texts
        return 99

    monkeypatch.setattr(token_count, "estimate_prompt_tokens_bounded", _spy)
    body = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {"role": "user", "content": "查看天气"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Weather",
                        "input": {"city": "北京"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "晴天"}],
            },
        ],
        "tools": [
            {"name": "Weather", "description": "天气查询", "input_schema": {"type": "object"}}
        ],
    }
    assert _count_request_tokens(body) == 99
    assert captured["max_chars"] == COUNT_TOKENS_MAX_CHARS
    assistant_msg = next(m for m in captured["messages"] if m["role"] == "assistant")
    assert assistant_msg["tool_calls"][0]["function"]["arguments"] == {"city": "北京"}
    assert any("天气查询" in item for item in captured["extra_texts"])


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"model": 123, "messages": []}, "Invalid field: model must be a string"),
        ({"model": "m", "messages": "bad"}, "Invalid field: messages must be an array"),
        ({"model": "m", "messages": ["bad"]}, "Invalid field: messages[0] must be an object"),
        (
            {
                "model": "m",
                "messages": [{"role": "user", "content": [{"type": "text", "text": 7}]}],
            },
            "Invalid field: messages[0].content[0].text must be a string",
        ),
        (
            {
                "model": "m",
                "system": [{"type": "text", "text": ["bad"]}],
                "messages": [{"role": "user", "content": "ok"}],
            },
            "Invalid field: system[0].text must be a string",
        ),
        (
            {"model": "m", "messages": [], "metadata": "bad"},
            "Invalid field: metadata must be an object",
        ),
        (
            {"model": "m", "messages": [], "max_tokens": "10"},
            "Invalid field: max_tokens must be a number",
        ),
        (
            {"model": "m", "messages": [], "tools": "bad"},
            "Invalid field: tools must be an array",
        ),
        (
            {"model": "m", "messages": [], "tools": ["bad"]},
            "Invalid field: tools[0] must be an object",
        ),
        (
            {
                "model": "m",
                "system": [{"type": "text", "text": None}],
                "messages": [{"role": "user", "content": [{"type": "text", "text": ""}]}],
                "tools": [],
                "max_tokens": 64,
            },
            None,
        ),
    ],
)
def test_shape_error_and_text_block_problem(body: dict[str, Any], expected: str | None) -> None:
    """Shape checks reject non-string text blocks and mistyped top-level fields before claim."""
    assert _shape_error(body) == expected
    assert _text_block_problem("plain", "messages[0].content") is None


def test_unreadable_document_message_names_requested_model() -> None:
    """The refusal names the model and says how to send a document or an image."""
    msg = _unreadable_document_message("glm-4.7")
    assert "Model 'glm-4.7'" in msg
    assert "send the document's text, or the image as base64 or a URL" in msg
