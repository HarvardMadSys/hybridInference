"""Unit tests for pure Anthropic Messages SSE accumulation and stream usage recovery."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

from serving.adapters.anthropic_translator import INPUT_SEED_SINK_KEY, OPENAI_USAGE_SINK_KEY
from serving.adapters.dispatch_watch import NO_FLOOR, OUTPUT_CAP_BOUND, OutputFloor
from serving.protocols.anthropic import accumulator
from serving.protocols.anthropic.accumulator import (
    _ESTIMATE_CHAR_CAP,
    _MAX_CONTENT_BLOCKS,
    _accumulated_output_text,
    _anthropic_prompt_counts,
    _apply_sse_payload,
    _bounded_text_tokens,
    _finalize_response_acc,
    _Fragments,
    _hidden_reasoning_floor,
    _is_content_delta,
    _is_message_end,
    _relayed_output,
    _resolve_stream_usage,
    _with_reported_usage,
)


def test_accumulator_module_has_zero_network_storage_or_routing_imports() -> None:
    source = Path(accumulator.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden_prefixes = (
        "aiohttp",
        "httpx",
        "fastapi",
        "routing",
        "serving.http",
        "serving.storage",
    )
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    offenders = [
        mod
        for mod in imported
        if any(mod == prefix or mod.startswith(f"{prefix}.") for prefix in forbidden_prefixes)
    ]
    assert offenders == []


def test_content_delta_and_message_end_predicates() -> None:
    assert _is_content_delta("content_block_delta", {"delta": {"text": "hi"}}) is True
    assert _is_content_delta("content_block_delta", {"delta": {"thinking": "hmm"}}) is True
    assert _is_content_delta("content_block_delta", {"delta": {"partial_json": '{"a":1}'}}) is True
    assert _is_content_delta("content_block_delta", {"delta": {"signature": "sig"}}) is False
    assert _is_content_delta("message_start", {"delta": {"text": "hi"}}) is False

    assert _is_message_end("message_stop", {"type": "message_stop"}) is True
    assert _is_message_end("message_delta", {"delta": {"stop_reason": "end_turn"}}) is True
    assert _is_message_end("message_delta", {"delta": {"stop_reason": None}}) is False


def test_accumulator_streams_fragments_and_finalizes_tool_blocks() -> None:
    acc = _apply_sse_payload(
        None,
        "message_start",
        {
            "message": {
                "id": "msg_1",
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 25, "cache_read_input_tokens": 100, "output_tokens": 1},
            }
        },
    )
    assert acc is not None
    # Out-of-range block indices are safely dropped without growing content list
    _apply_sse_payload(acc, "content_block_start", {"index": -1, "content_block": {"type": "text"}})
    _apply_sse_payload(
        acc,
        "content_block_start",
        {"index": _MAX_CONTENT_BLOCKS, "content_block": {"type": "text"}},
    )
    assert acc["content"] == []

    _apply_sse_payload(
        acc,
        "content_block_start",
        {"index": 0, "content_block": {"type": "thinking", "thinking": ""}},
    )
    _apply_sse_payload(
        acc,
        "content_block_delta",
        {"index": 0, "delta": {"type": "thinking_delta", "thinking": "step 1"}},
    )
    assert isinstance(acc["content"][0]["thinking"], _Fragments)

    _apply_sse_payload(
        acc,
        "content_block_start",
        {"index": 1, "content_block": {"type": "tool_use", "id": "tu_1", "name": "read_file"}},
    )
    _apply_sse_payload(
        acc,
        "content_block_delta",
        {"index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path":'}},
    )
    _apply_sse_payload(
        acc,
        "content_block_delta",
        {"index": 1, "delta": {"type": "input_json_delta", "partial_json": '"a.py"}'}},
    )
    _apply_sse_payload(
        acc,
        "message_delta",
        {
            "delta": {"stop_reason": "tool_use"},
            "usage": {"input_tokens": 0, "output_tokens": 42},
        },
    )

    final = _finalize_response_acc(acc)
    assert final is not None
    assert final["content"][0]["thinking"] == "step 1"
    assert final["content"][1]["input"] == {"path": "a.py"}
    assert "_partial_json" not in final["content"][1]
    assert final["stop_reason"] == "tool_use"
    # Earlier non-zero input_tokens is not clobbered by 0 in message_delta
    assert final["usage"]["input_tokens"] == 25
    assert final["usage"]["output_tokens"] == 42
    assert _relayed_output(final) is True
    assert "read_file" in _accumulated_output_text(final, thinking=False)
    assert "step 1" not in _accumulated_output_text(final, thinking=False)


def test_stream_usage_recovery_floor_and_reported_midstream_usage() -> None:
    # Bounded text heuristic past _ESTIMATE_CHAR_CAP
    huge = "a" * (_ESTIMATE_CHAR_CAP + 20)
    assert _bounded_text_tokens(huge) == len(huge) // 4

    assert _anthropic_prompt_counts(
        {"prompt_tokens": 150, "completion_tokens": 10, "cache_read_tokens": 100}
    ) == {"input_tokens": 50, "cache_read_input_tokens": 100}

    # Translator seed is ignored as unconfirmed guess and replaced by request estimate
    seeded_sink = {INPUT_SEED_SINK_KEY: 12}
    acc = {
        "content": [{"type": "text", "text": "partial output text"}],
        "usage": {"input_tokens": 12, "output_tokens": 1},
    }
    payload = {
        "system": "You are helpful.",
        "messages": [{"role": "user", "content": "Explain quantum tunneling in detail."}],
    }
    usage, estimated = _resolve_stream_usage(
        seeded_sink,
        acc,
        payload,
        output_floor=500,
    )
    assert estimated is True
    assert usage["input_tokens"] > 0
    assert usage["output_tokens"] == 500

    # Hidden reasoning floor activates only once output was relayed
    fake_dispatch = SimpleNamespace(
        output_floor=lambda _rate: OutputFloor(tokens=1024, bound=OUTPUT_CAP_BOUND)
    )
    assert _hidden_reasoning_floor({"content": []}, fake_dispatch) == NO_FLOOR
    assert _hidden_reasoning_floor(acc, fake_dispatch) == OutputFloor(
        tokens=1024, bound=OUTPUT_CAP_BOUND
    )

    # Mid-stream reported usage raises completion_tokens to at least relayed output
    merged, raised = _with_reported_usage(
        {},
        {"prompt_tokens": 80, "completion_tokens": 1},
        {"content": [{"type": "text", "text": "word " * 40}]},
    )
    assert raised is True
    assert merged[OPENAI_USAGE_SINK_KEY]["prompt_tokens"] == 80
    assert merged[OPENAI_USAGE_SINK_KEY]["completion_tokens"] > 1
