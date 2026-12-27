"""Protocol-specific input profiles, payload builders, stream validators, and parity helpers.

Implements PR 5 (Section 6.3 & Section 9 of the HybridInference benchmark design):

* Supported client protocols: ``chat`` (OpenAI ``/v1/chat/completions``) and
  ``messages`` (Anthropic ``/v1/messages`` translated to an OpenAI-compatible
  upstream). ``responses`` is explicitly deferred.
* Minimum representative input profiles:
  - ``short_en_1k``: ~1 KiB English short chat
  - ``zh_multi_turn_100k``: ~100 KiB Chinese multi-turn conversation
  - ``long_tools_300k``: ~300 KiB long context with tool definitions
  - ``custom``: legacy byte-sized synthetic padding
* Exact measurement of UTF-8 content bytes, serialized JSON request bytes, and
  gateway-consistent token estimates for every input profile.
* Strict Chat & Messages SSE/JSON parsers and integrity validators enforcing:
  - numbered content ordering (resilient to chunk splitting & merging)
  - first valid content timing excluding role-only / ``message_start`` /
    ``content_block_start`` / keepalive frames
  - separate reasoning (``reasoning_content`` / ``thinking_delta``) and
    tool-call (``delta.tool_calls`` / ``input_json_delta``) first-delta timing
  - full JSON object completeness validation for fragmented tool arguments
  - Anthropic block start/stop lifecycle and terminal ``message_delta`` /
    ``message_stop`` (or Chat ``finish_reason`` + ``[DONE]``) enforcement
  - detection of missing stop markers, trailing post-stop data, and
    end-of-stream duplicate full-text repetition
* Cross-protocol parity and short-vs-long context / metadata-vs-full-content
  overhead summaries.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

ProtocolName = Literal["chat", "messages"]
InputProfileName = Literal["custom", "short_en_1k", "zh_multi_turn_100k", "long_tools_300k"]

SUPPORTED_PROTOCOLS: tuple[str, ...] = ("chat", "messages")
DEFERRED_PROTOCOLS: tuple[str, ...] = ("responses",)
VALID_INPUT_PROFILES: tuple[str, ...] = (
    "custom",
    "short_en_1k",
    "zh_multi_turn_100k",
    "long_tools_300k",
)

ANTHROPIC_VERSION = "2023-06-01"
PAYLOAD_TAG_PLACEHOLDER = "__BENCH_TAG__"

_FRAME_MARKER_RE = re.compile(r"\[(\d{6})\]")
_REASONING_MARKER_RE = re.compile(r"\[R(\d{6})\]")

# Fixed target sizes for the Section 6.3 minimum input profiles.
_INPUT_PROFILE_TARGETS: dict[str, dict[str, Any]] = {
    "short_en_1k": {
        "target_utf8_bytes": 1024,
        "description": "1 KiB English short chat",
        "language": "en",
        "turns": 1,
        "tools": 0,
    },
    "zh_multi_turn_100k": {
        "target_utf8_bytes": 100 * 1024,
        "description": "100 KiB Chinese multi-turn conversation",
        "language": "zh",
        "turns": 8,
        "tools": 0,
    },
    "long_tools_300k": {
        "target_utf8_bytes": 300 * 1024,
        "description": "300 KiB long context with tool definitions",
        "language": "mixed",
        "turns": 12,
        "tools": 12,
    },
}


@dataclass(frozen=True)
class InputProfileMetrics:
    """Measured size and token-estimate metadata for one concrete protocol + input profile."""

    input_profile: str
    protocol: str
    content_utf8_bytes: int
    serialized_request_bytes: int
    estimated_tokens: int
    message_count: int
    tool_count: int
    supports_tools: bool
    description: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize input profile metrics into a JSON-safe mapping."""
        return asdict(self)


def validate_protocol_name(protocol: str) -> ProtocolName:
    """Validate protocol selection, explicitly reporting deferred ``responses``."""
    if protocol in SUPPORTED_PROTOCOLS:
        return protocol  # type: ignore[return-value]
    if protocol in DEFERRED_PROTOCOLS:
        raise ValueError(
            "protocol 'responses' is deferred to a follow-up PR; "
            "supported protocols are 'chat' and 'messages'"
        )
    raise ValueError(
        f"unsupported protocol {protocol!r} (expected one of {', '.join(SUPPORTED_PROTOCOLS)})"
    )


def validate_input_profile_name(profile: str) -> InputProfileName:
    """Validate input profile name."""
    if profile in VALID_INPUT_PROFILES:
        return profile  # type: ignore[return-value]
    raise ValueError(
        f"unsupported input_profile {profile!r} (expected one of {', '.join(VALID_INPUT_PROFILES)})"
    )


def protocol_endpoint_path(protocol: str) -> str:
    """Return the HTTP path for a client protocol."""
    proto = validate_protocol_name(protocol)
    return "/v1/messages" if proto == "messages" else "/v1/chat/completions"


def expected_log_surface(protocol: str) -> str | None:
    """Return the ``api_logs.metadata.surface`` label written by the real gateway.

    ``/v1/messages`` sets ``metadata.surface == "anthropic_messages"``, whereas
    ``/v1/chat/completions`` leaves ``metadata.surface`` unset (``None``).
    """
    proto = validate_protocol_name(protocol)
    return "anthropic_messages" if proto == "messages" else None


def direct_calibration_protocol(protocol: str) -> ProtocolName:
    """Return the upstream-compatible protocol for direct calibration against the OpenAI Mock.

    Section 6.3 prohibits sending Anthropic ``/v1/messages`` requests directly to an
    OpenAI-only Chat Mock. Direct calibration therefore uses the equivalent OpenAI
    upstream ``chat`` request carrying identical logical content and latency plan.
    """
    validate_protocol_name(protocol)
    return "chat"


def _trim_utf8_bytes(text: str, target_bytes: int) -> str:
    """Trim *text* cleanly to at most *target_bytes* UTF-8 bytes without splitting codepoints."""
    raw = text.encode("utf-8")
    if len(raw) <= target_bytes:
        return text
    trimmed = raw[:target_bytes]
    while trimmed and (trimmed[-1] & 0xC0) == 0x80:
        trimmed = trimmed[:-1]
    if trimmed and trimmed[-1] >= 0x80:
        # Verify the leading byte starts a complete UTF-8 sequence inside trimmed.
        try:
            return trimmed.decode("utf-8")
        except UnicodeDecodeError:
            while trimmed and (trimmed[-1] & 0xC0) == 0x80:
                trimmed = trimmed[:-1]
            if trimmed:
                trimmed = trimmed[:-1]
    return trimmed.decode("utf-8", errors="ignore")


def _repeat_to_utf8_bytes(unit: str, target_bytes: int) -> str:
    if target_bytes <= 0:
        return ""
    unit_b = len(unit.encode("utf-8"))
    reps = (target_bytes // max(1, unit_b)) + 2
    return _trim_utf8_bytes(unit * reps, target_bytes)


def _synthetic_tool_definitions(count: int) -> list[dict[str, Any]]:
    """Build deterministic canonical tool definitions shared by Chat and Messages."""
    tools: list[dict[str, Any]] = []
    for idx in range(count):
        name = "bench_lookup" if idx == 0 else f"bench_tool_{idx:02d}"
        tools.append(
            {
                "name": name,
                "description": (
                    f"Synthetic benchmark tool #{idx} for deterministic schema validation, "
                    "context serialization measurement, and tool-argument streaming checks."
                ),
                "schema": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": f"Virtual workspace path handled by tool {idx}.",
                        },
                        "lines": {
                            "type": "integer",
                            "description": "Maximum number of lines to inspect.",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["summary", "full", "checksum"],
                            "description": "Inspection mode for the synthetic target.",
                        },
                        "filters": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional deterministic filter patterns.",
                        },
                    },
                    "required": ["path"],
                },
            }
        )
    return tools


def _canonical_conversation(
    input_profile: str,
    *,
    tag: str,
    prompt_bytes: int = 1024,
) -> tuple[str | None, list[dict[str, str]], list[dict[str, Any]], str]:
    """Build identical logical ``(system, messages, canonical_tools, description)`` for both protocols."""
    profile = validate_input_profile_name(input_profile)
    if profile == "custom":
        unit = "HybridInference benchmark synthetic English context padding text. "
        pad_target = max(0, prompt_bytes - len(tag.encode("utf-8")) - 1)
        pad = _repeat_to_utf8_bytes(unit, pad_target)
        user_content = f"{tag} {pad}".strip()
        return None, [{"role": "user", "content": user_content}], [], f"custom ({prompt_bytes} B)"

    spec = _INPUT_PROFILE_TARGETS[profile]
    target_bytes = int(spec["target_utf8_bytes"])
    tag_bytes = len(tag.encode("utf-8")) + 1

    if profile == "short_en_1k":
        system = "You are a concise gateway benchmark assistant."
        unit = (
            "Synthetic English short chat turn for cross-protocol translation parity, "
            "ordering verification, and usage accounting. "
        )
        rem = max(32, target_bytes - len(system.encode("utf-8")) - tag_bytes)
        user_msg = f"{tag} {_repeat_to_utf8_bytes(unit, rem)}"
        return system, [{"role": "user", "content": user_msg}], [], spec["description"]

    if profile == "zh_multi_turn_100k":
        system = "你是混合推理网关基准测试助手，请严格保持多轮中文对话上下文并输出编号内容。"  # noqa: RUF001
        turns = int(spec["turns"])  # 8 user/assistant pairs -> 17 messages ending on user
        unit_u = "用户多轮中文上下文测试语料：网关需要验证高并发流式转发、字节统计、账单核算与跨协议一致性。"  # noqa: RUF001
        unit_a = "助手历史回复摘要：已完成前序分片检查、首帧计时配对、日志落库与预算预留核验。"  # noqa: RUF001
        body_budget = max(1024, target_bytes - len(system.encode("utf-8")) - tag_bytes)
        total_msgs = (turns * 2) + 1
        per_msg_bytes = max(64, body_budget // total_msgs)
        messages: list[dict[str, str]] = []
        for turn in range(turns):
            u_prefix = f"第{turn + 1}轮提问："  # noqa: RUF001
            a_prefix = f"第{turn + 1}轮回答："  # noqa: RUF001
            messages.append(
                {
                    "role": "user",
                    "content": u_prefix
                    + _repeat_to_utf8_bytes(
                        unit_u, max(16, per_msg_bytes - len(u_prefix.encode("utf-8")))
                    ),
                }
            )
            messages.append(
                {
                    "role": "assistant",
                    "content": a_prefix
                    + _repeat_to_utf8_bytes(
                        unit_a, max(16, per_msg_bytes - len(a_prefix.encode("utf-8")))
                    ),
                }
            )
        final_prefix = f"{tag} 最终轮请求："  # noqa: RUF001
        used = len(system.encode("utf-8")) + sum(
            len(m["content"].encode("utf-8")) for m in messages
        )
        rem_final = max(64, target_bytes - used - len(final_prefix.encode("utf-8")))
        messages.append(
            {
                "role": "user",
                "content": final_prefix + _repeat_to_utf8_bytes(unit_u, rem_final),
            }
        )
        return system, messages, [], spec["description"]

    # long_tools_300k: 300 KiB long context + 12 structured tool definitions
    system = (
        "You are a long-context coding and tool-use benchmark assistant. "
        "Inspect the multi-turn technical transcript and tool schemas carefully."
    )
    tools = _synthetic_tool_definitions(int(spec["tools"]))
    turns = int(spec["turns"])
    unit_u = (
        "Long-context benchmark transcript chunk discussing gateway streaming translation, "
        "SSE block ordering, tool argument reassembly, and PostgreSQL spend reconciliation. "
        "长上下文混合语料补充用于校验大请求序列化与分词开销。"
    )
    unit_a = (
        "Acknowledged previous inspection turn: verified frame sequence integrity, "
        "tool schema validation, usage parity, and zero leaked reservations. "
    )
    tools_json_bytes = len(json.dumps(tools, ensure_ascii=False).encode("utf-8"))
    body_budget = max(
        4096, target_bytes - len(system.encode("utf-8")) - tools_json_bytes - tag_bytes
    )
    total_msgs = (turns * 2) + 1
    per_msg_bytes = max(128, body_budget // total_msgs)
    messages = []
    for turn in range(turns):
        u_prefix = f"[turn-{turn + 1:02d}-user] "
        a_prefix = f"[turn-{turn + 1:02d}-assistant] "
        messages.append(
            {
                "role": "user",
                "content": u_prefix
                + _repeat_to_utf8_bytes(
                    unit_u, max(32, per_msg_bytes - len(u_prefix.encode("utf-8")))
                ),
            }
        )
        messages.append(
            {
                "role": "assistant",
                "content": a_prefix
                + _repeat_to_utf8_bytes(
                    unit_a, max(32, per_msg_bytes - len(a_prefix.encode("utf-8")))
                ),
            }
        )
    final_prefix = f"{tag} [final-turn] "
    used = (
        len(system.encode("utf-8"))
        + tools_json_bytes
        + sum(len(m["content"].encode("utf-8")) for m in messages)
    )
    rem_final = max(128, target_bytes - used - len(final_prefix.encode("utf-8")))
    messages.append(
        {
            "role": "user",
            "content": final_prefix + _repeat_to_utf8_bytes(unit_u, rem_final),
        }
    )
    return system, messages, tools, spec["description"]


def expected_mock_tool_summaries(body: Mapping[str, Any], protocol: str) -> list[dict[str, Any]]:
    """Compute canonical OpenAI-shape tool summaries expected at the upstream Mock.

    Produces ``[{"type": "function", "name": ..., "schema_sha256": ..., "valid": True}]``
    matching Go ``summarizeMockTools`` byte-for-byte for both Chat and translated Messages.
    """
    proto = validate_protocol_name(protocol)
    raw_tools = body.get("tools")
    if not isinstance(raw_tools, list) or not raw_tools:
        return []
    out: list[dict[str, Any]] = []
    for item in raw_tools:
        if not isinstance(item, Mapping):
            continue
        if proto == "messages":
            name = str(item.get("name") or "")
            schema = item.get("input_schema")
            t_type = "function"
        else:
            t_type = str(item.get("type") or "")
            fn = item.get("function") if isinstance(item.get("function"), Mapping) else {}
            name = str(fn.get("name") or "")
            schema = fn.get("parameters")
        schema_hash = ""
        valid = False
        if isinstance(schema, Mapping):
            canon = json.dumps(
                schema, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            schema_hash = hashlib.sha256(canon).hexdigest()
            props = schema.get("properties")
            valid = (
                t_type == "function"
                and bool(name.strip())
                and schema.get("type") == "object"
                and isinstance(props, Mapping)
                and len(props) > 0
                and bool(schema_hash)
            )
        out.append(
            {
                "type": t_type,
                "name": name,
                "schema_sha256": schema_hash,
                "valid": valid,
            }
        )
    return out


class StreamingPrefixTracker:
    """Strictly validate an ordered SSE prefix up to a target frame count before disconnect.

    Rejects invalid JSON, ``error`` payloads, Anthropic block/delta type violations,
    out-of-order or duplicate frame markers, and premature stream termination, while
    tolerating multiple ordered frames coalesced into a single TCP read chunk (e.g.
    ``[0, 1]`` followed by ``[2, 3]``).
    """

    def __init__(self, protocol: str, *, target_frames: int) -> None:
        self.protocol = validate_protocol_name(protocol)
        self.target_frames = int(target_frames)
        self.expected_next = 0
        self.frames_seen: list[int] = []
        self.errors: list[str] = []
        self.reached_target = False
        self._sse_buf = b""
        self._pending_text = ""
        self._saw_finish = False
        self._saw_msg_start = False
        self._saw_msg_delta = False
        self._open_block_idx: int | None = None
        self._open_block_type: str | None = None
        self._expected_next_block_idx = 0

    def _on_frame(self, idx: int) -> None:
        if self.reached_target or self.errors:
            return
        if idx != self.expected_next:
            self.errors.append(f"prefix_frame_order:got={idx},expected={self.expected_next}")
            return
        self.frames_seen.append(idx)
        self.expected_next += 1
        if self.expected_next >= self.target_frames:
            self.reached_target = True

    def feed(self, raw_bytes: bytes) -> bool:
        """Consume raw SSE bytes; return True when target frames are reached or an error occurs."""
        if self.reached_target or self.errors:
            return True
        self._sse_buf += raw_bytes
        while b"\n" in self._sse_buf:
            if self.reached_target or self.errors:
                break
            line_b, self._sse_buf = self._sse_buf.split(b"\n", 1)
            line = line_b.rstrip(b"\r").decode("utf-8", errors="replace")
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            if payload == "[DONE]":
                if not self.reached_target:
                    self.errors.append(f"premature_done:frames={self.expected_next}")
                break
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                self.errors.append("prefix_invalid_json")
                break
            if not isinstance(obj, dict):
                self.errors.append("prefix_non_object_event")
                break
            if obj.get("error") is not None:
                self.errors.append("prefix_error_event")
                break

            if self.protocol == "messages":
                ev_type = str(obj.get("type") or "")
                if ev_type == "ping":
                    continue
                if ev_type == "error":
                    self.errors.append("prefix_messages_error_event")
                    break
                if ev_type == "message_start":
                    if self._saw_msg_start:
                        self.errors.append("prefix_duplicate_message_start")
                        break
                    self._saw_msg_start = True
                    continue
                if not self._saw_msg_start:
                    self.errors.append(f"prefix_event_before_message_start:{ev_type}")
                    break
                if ev_type == "content_block_start":
                    b_idx = obj.get("index")
                    cb = obj.get("content_block")
                    b_type = str(cb.get("type") or "") if isinstance(cb, dict) else ""
                    if (
                        self._saw_msg_delta
                        or self._open_block_idx is not None
                        or b_idx != self._expected_next_block_idx
                        or not b_type
                    ):
                        self.errors.append("prefix_invalid_content_block_start")
                        break
                    elif isinstance(b_idx, int):
                        self._open_block_idx = b_idx
                        self._open_block_type = b_type
                        self._expected_next_block_idx = b_idx + 1
                    continue
                if ev_type == "content_block_delta":
                    b_idx = obj.get("index")
                    delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
                    d_type = str(delta.get("type") or "")
                    if (
                        self._saw_msg_delta
                        or self._open_block_idx is None
                        or b_idx != self._open_block_idx
                    ):
                        self.errors.append("prefix_delta_closed_or_wrong_block")
                        break
                    if d_type == "text_delta":
                        if self._open_block_type != "text":
                            self.errors.append(f"prefix_text_delta_in_{self._open_block_type}")
                            break
                        text = delta.get("text")
                        if isinstance(text, str) and text:
                            self._pending_text = _consume_numbered_markers(
                                self._pending_text + text, on_frame=self._on_frame
                            )
                    elif d_type in ("thinking_delta", "signature_delta"):
                        if self._open_block_type != "thinking":
                            self.errors.append(f"prefix_thinking_delta_in_{self._open_block_type}")
                            break
                    elif d_type == "input_json_delta":
                        if self._open_block_type != "tool_use":
                            self.errors.append(f"prefix_input_json_in_{self._open_block_type}")
                            break
                    else:
                        self.errors.append(f"prefix_unknown_delta_type:{d_type}")
                        break
                    if self.reached_target or self.errors:
                        break
                    continue
                if ev_type == "content_block_stop":
                    b_idx = obj.get("index")
                    if self._open_block_idx is None or b_idx != self._open_block_idx:
                        self.errors.append("prefix_invalid_content_block_stop")
                        break
                    else:
                        self._open_block_idx = None
                        self._open_block_type = None
                    continue
                if ev_type == "message_delta":
                    if self._saw_msg_delta or self._open_block_idx is not None:
                        self.errors.append("prefix_invalid_message_delta")
                        break
                    self._saw_msg_delta = True
                    if not self.reached_target:
                        self.errors.append(f"premature_message_delta:frames={self.expected_next}")
                        break
                    continue
                if ev_type == "message_stop":
                    if not self.reached_target:
                        self.errors.append(f"premature_message_stop:frames={self.expected_next}")
                    break
            else:
                choices = obj.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                    has_delta_payload = isinstance(delta, dict) and (
                        bool(delta.get("content"))
                        or bool(delta.get("reasoning_content"))
                        or bool(delta.get("tool_calls"))
                    )
                    if self._saw_finish and has_delta_payload:
                        self.errors.append("prefix_content_after_finish")
                        break
                    if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                        text = delta["content"]
                        if text:
                            self._pending_text = _consume_numbered_markers(
                                self._pending_text + text, on_frame=self._on_frame
                            )
                    if self.reached_target or self.errors:
                        break
                    finish_reason = choice.get("finish_reason")
                    if finish_reason is not None and finish_reason != "":
                        if self._saw_finish:
                            self.errors.append("prefix_duplicate_finish_reason")
                            break
                        self._saw_finish = True
                        if not self.reached_target:
                            self.errors.append(
                                f"premature_finish_reason:{finish_reason}:frames={self.expected_next}"
                            )
                            break
        return self.reached_target or bool(self.errors)


def serialize_protocol_body(body: Mapping[str, Any]) -> bytes:
    """Serialize a protocol request body as compact UTF-8 JSON matching measured wire bytes."""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def format_go_bench_tag(
    *,
    bench_id: str,
    padding_style: str = "streaming",
    frames: int = 0,
    interval_ms: float = 0.0,
    plan: str | None = None,
    ttft_ms: float | None = None,
    stall_spec: str = "",
) -> str:
    """Format the exact bracket control tag generated by Go ``engine.go`` for each runner mode."""
    if plan == "long":
        stall_tag = f"[stall_after_frame:{stall_spec}]" if stall_spec else ""
        eff_ttft = float(ttft_ms) if ttft_ms is not None else 0.0
        return (
            f"[bench_id:{bench_id}][plan:long][ttft_ms:{eff_ttft:.3f}]"
            f"[frames:{frames}][interval_ms:{interval_ms:.3f}]{stall_tag}"
        )
    if plan == "short":
        eff_ttft = float(ttft_ms) if ttft_ms is not None else 0.0
        if frames > 0:
            return (
                f"[bench_id:{bench_id}][plan:short][ttft_ms:{eff_ttft:.3f}]"
                f"[frames:{frames}][interval_ms:{interval_ms:.3f}]"
            )
        return f"[bench_id:{bench_id}][plan:short][ttft_ms:{eff_ttft:.3f}]"
    if padding_style == "streaming":
        return f"[bench_id:{bench_id}][frames:{frames}][interval_ms:{interval_ms:.3f}]"
    return f"[bench_id:{bench_id}]"


def build_go_rendered_payload(
    *,
    protocol: str,
    model: str,
    input_profile: str,
    bench_id: str,
    stream: bool,
    frames: int,
    interval_ms: float = 0.0,
    prompt_bytes: int = 1024,
    padding_style: str = "streaming",
    plan: str | None = None,
    ttft_ms: float | None = None,
    stall_spec: str = "",
    include_tools: bool = False,
) -> tuple[dict[str, Any], bytes]:
    """Build the exact JSON body and UTF-8 bytes sent by Go after ``__BENCH_TAG__`` replacement.

    Matches ``write_payload_template`` + ``bytes.Replace(tmpl, "__BENCH_TAG__", tag, 1)``
    byte-for-byte without shrinking template padding by ``len(tag) - len("__BENCH_TAG__")``.
    """
    tmpl_body, _, _ = build_protocol_request(
        protocol=protocol,
        model=model,
        input_profile=input_profile,
        bench_id="template",
        stream=stream,
        frames=frames,
        prompt_bytes=prompt_bytes,
        include_tools=include_tools,
        tag_override=PAYLOAD_TAG_PLACEHOLDER,
    )
    tmpl_bytes = serialize_protocol_body(tmpl_body)
    go_tag = format_go_bench_tag(
        bench_id=bench_id,
        padding_style=padding_style,
        frames=frames,
        interval_ms=interval_ms,
        plan=plan,
        ttft_ms=ttft_ms,
        stall_spec=stall_spec,
    )
    rendered_bytes = tmpl_bytes.replace(
        PAYLOAD_TAG_PLACEHOLDER.encode("utf-8"), go_tag.encode("utf-8"), 1
    )
    rendered_body = json.loads(rendered_bytes.decode("utf-8"))
    return rendered_body, rendered_bytes


def build_protocol_request(
    *,
    protocol: str,
    model: str,
    input_profile: str = "short_en_1k",
    bench_id: str = "bench-proto-0",
    stream: bool = True,
    frames: int = 8,
    interval_ms: float = 10.0,
    ttft_ms: float | None = None,
    plan: str | None = None,
    extra_tags: Sequence[str] = (),
    prompt_bytes: int = 1024,
    max_tokens: int | None = None,
    include_tools: bool = False,
    tag_override: str | None = None,
) -> tuple[dict[str, Any], dict[str, str], InputProfileMetrics]:
    """Build a protocol-native request body, headers, and exact size/token metrics.

    Both ``chat`` and ``messages`` receive the exact same logical conversation,
    system prompt, tool schemas, and Mock control tags so translation parity and
    overhead comparisons are apples-to-apples.
    """
    proto = validate_protocol_name(protocol)
    profile = validate_input_profile_name(input_profile)

    if tag_override is not None:
        tag = tag_override
    else:
        parts = [f"[bench_id:{bench_id}]"]
        if plan:
            parts.append(f"[plan:{plan}]")
        if ttft_ms is not None:
            parts.append(f"[ttft_ms:{ttft_ms:.3f}]")
        if stream and frames > 0:
            parts.append(f"[frames:{frames}][interval_ms:{interval_ms:.3f}]")
        for extra in extra_tags:
            if extra:
                parts.append(extra)
        tag = "".join(parts)

    system_text, messages, canonical_tools, description = _canonical_conversation(
        profile, tag=tag, prompt_bytes=prompt_bytes
    )
    if include_tools and not canonical_tools:
        canonical_tools = _synthetic_tool_definitions(1)

    eff_max_tokens = max_tokens if max_tokens is not None else max(64, frames * 4 if stream else 64)

    if proto == "chat":
        oai_messages: list[dict[str, Any]] = []
        if system_text:
            oai_messages.append({"role": "system", "content": system_text})
        oai_messages.extend({"role": m["role"], "content": m["content"]} for m in messages)
        body: dict[str, Any] = {
            "model": model,
            "stream": stream,
            "max_tokens": eff_max_tokens,
            "messages": oai_messages,
        }
        if stream:
            body["stream_options"] = {"include_usage": True}
        if canonical_tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["schema"],
                    },
                }
                for t in canonical_tools
            ]
        headers = {
            "Content-Type": "application/json",
            "X-Request-ID": bench_id,
            "User-Agent": bench_id,
        }
    else:
        body = {
            "model": model,
            "max_tokens": eff_max_tokens,
            "stream": stream,
            "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
        }
        if system_text:
            body["system"] = system_text
        if canonical_tools:
            body["tools"] = [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "input_schema": t["schema"],
                }
                for t in canonical_tools
            ]
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": ANTHROPIC_VERSION,
            "X-Request-ID": bench_id,
            "User-Agent": bench_id,
        }

    content_utf8_bytes = (len(system_text.encode("utf-8")) if system_text else 0) + sum(
        len(m["content"].encode("utf-8")) for m in messages
    )
    if canonical_tools:
        content_utf8_bytes += len(json.dumps(canonical_tools, ensure_ascii=False).encode("utf-8"))
    serialized_bytes = len(serialize_protocol_body(body))
    est_tokens = _estimate_request_tokens(system_text, messages, canonical_tools)

    metrics = InputProfileMetrics(
        input_profile=profile,
        protocol=proto,
        content_utf8_bytes=content_utf8_bytes,
        serialized_request_bytes=serialized_bytes,
        estimated_tokens=est_tokens,
        message_count=len(messages) + (1 if system_text else 0),
        tool_count=len(canonical_tools),
        supports_tools=bool(canonical_tools),
        description=description,
    )
    return body, headers, metrics


def _estimate_request_tokens(
    system_text: str | None,
    messages: Sequence[Mapping[str, str]],
    canonical_tools: Sequence[Mapping[str, Any]],
) -> int:
    """Estimate prompt tokens using the gateway's own bounded tokenizer."""
    try:
        from serving.utils.tokens import estimate_prompt_tokens_bounded

        oai_msgs: list[dict[str, Any]] = []
        if system_text:
            oai_msgs.append({"role": "system", "content": system_text})
        oai_msgs.extend({"role": m["role"], "content": m["content"]} for m in messages)
        extra = (json.dumps(list(canonical_tools), ensure_ascii=False),) if canonical_tools else ()
        return int(
            estimate_prompt_tokens_bounded(
                oai_msgs,
                max_chars=2_000_000,
                extra_texts=extra,
            )
        )
    except Exception:
        total_chars = (len(system_text) if system_text else 0) + sum(
            len(m["content"]) for m in messages
        )
        if canonical_tools:
            total_chars += len(json.dumps(list(canonical_tools), ensure_ascii=False))
        return max(1, total_chars // 4)


def measure_input_profile(
    input_profile: str,
    *,
    protocol: str = "chat",
    model: str = "bench-chat",
    stream: bool = True,
    frames: int = 8,
    prompt_bytes: int = 1024,
) -> InputProfileMetrics:
    """Measure UTF-8 bytes, serialized JSON bytes, and token estimate for an input profile."""
    _, _, metrics = build_protocol_request(
        protocol=protocol,
        model=model,
        input_profile=input_profile,
        bench_id="measure-0",
        stream=stream,
        frames=frames,
        prompt_bytes=prompt_bytes,
    )
    return metrics


def write_payload_template(
    dst_path: Path,
    *,
    protocol: str,
    model: str,
    input_profile: str,
    stream: bool,
    frames: int,
    prompt_bytes: int = 1024,
    include_tools: bool = False,
) -> InputProfileMetrics:
    """Write a pre-marshaled JSON payload template containing ``__BENCH_TAG__`` for Go engine."""
    body, _, metrics = build_protocol_request(
        protocol=protocol,
        model=model,
        input_profile=input_profile,
        bench_id="template",
        stream=stream,
        frames=frames,
        prompt_bytes=prompt_bytes,
        include_tools=include_tools,
        tag_override=PAYLOAD_TAG_PLACEHOLDER,
    )
    raw = serialize_protocol_body(body).decode("utf-8")
    if PAYLOAD_TAG_PLACEHOLDER not in raw:
        raise ValueError("payload template missing __BENCH_TAG__ placeholder")
    dst_path.write_text(raw, encoding="utf-8")
    return metrics


def attach_auth_headers(headers: dict[str, str], *, protocol: str, api_key: str) -> dict[str, str]:
    """Return *headers* with protocol-appropriate API key authentication attached."""
    out = dict(headers)
    if not api_key:
        return out
    proto = validate_protocol_name(protocol)
    if proto == "messages":
        out["x-api-key"] = api_key
    else:
        out["Authorization"] = f"Bearer {api_key}"
    return out


# ---------------------------------------------------------------------------
# Strict SSE & JSON response validators (Chat & Messages)
# ---------------------------------------------------------------------------


def is_complete_json_object(raw: str) -> tuple[bool, dict[str, Any] | None]:
    """Return ``(True, parsed_dict)`` iff *raw* parses cleanly as a single JSON object."""
    if not isinstance(raw, str) or not raw.strip():
        return False, None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return False, None
    if not isinstance(parsed, dict):
        return False, None
    return True, parsed


def _consume_numbered_markers(
    pending: str,
    *,
    on_frame: Any,
) -> str:
    """Consume complete ``[000000]`` markers from *pending*, preserving split marker prefixes."""
    while pending:
        start = pending.find("[")
        if start < 0:
            return ""
        if start > 0:
            pending = pending[start:]
        if len(pending) < 8:
            if all("0" <= ch <= "9" for ch in pending[1:]):
                return pending
            pending = pending[1:]
            continue
        if pending[7] == "]" and all("0" <= ch <= "9" for ch in pending[1:7]):
            on_frame(int(pending[1:7]))
            pending = pending[8:]
            continue
        pending = pending[1:]
    return ""


def _parse_sse_events(
    chunks: Sequence[bytes | tuple[int, bytes]],
) -> list[tuple[int, str, str, int]]:
    """Parse raw SSE byte chunks (or ``(ts_us, bytes)`` pairs) into ``(ts_us, event, data, raw_bytes)``.

    Ignores SSE comment lines (e.g. ``: keepalive``) while still tracking wire bytes.
    """
    events: list[tuple[int, str, str, int]] = []
    buf = b""
    cur_event = ""
    cur_data: list[str] = []
    cur_bytes = 0
    last_ts = 0

    def _flush(ts_us: int) -> None:
        nonlocal cur_event, cur_data, cur_bytes
        if cur_data:
            events.append((ts_us, cur_event, "\n".join(cur_data), cur_bytes))
        cur_event = ""
        cur_data = []
        cur_bytes = 0

    for idx, item in enumerate(chunks):
        if isinstance(item, tuple):
            ts_us, raw = int(item[0]), item[1]
        else:
            ts_us, raw = idx * 1000, item
        last_ts = ts_us
        buf += raw
        while b"\n" in buf:
            line_b, buf = buf.split(b"\n", 1)
            raw_len = len(line_b) + 1
            line = line_b.rstrip(b"\r").decode("utf-8", errors="replace")
            if line == "":
                _flush(ts_us)
                continue
            if line.startswith(":"):
                continue
            cur_bytes += raw_len
            if line.startswith("event:"):
                cur_event = line[6:].strip()
            elif line.startswith("data:"):
                val = line[5:]
                if val.startswith(" "):
                    val = val[1:]
                cur_data.append(val)
    if buf:
        line = buf.rstrip(b"\r").decode("utf-8", errors="replace")
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            cur_data.append(val)
            cur_bytes += len(buf)
    _flush(last_ts)
    return events


def validate_chat_sse_stream(
    chunks: Sequence[bytes | tuple[int, bytes]],
    *,
    expected_frames: int | None = None,
    expected_prompt_tokens: int | None = 16,
    expected_completion_tokens: int | None = None,
    expected_finish_reason: str | None = "stop",
    expect_tool_calls: bool = False,
    expected_tool_count: int | None = None,
    expected_tool_name: str | None = None,
    expected_reasoning_frames: int = 0,
    require_usage: bool = True,
) -> dict[str, Any]:
    """Validate an OpenAI Chat Completions SSE stream with strict content/tool/stop/usage checks."""
    wire_bytes = sum(len(item[1] if isinstance(item, tuple) else item) for item in chunks)
    events = _parse_sse_events(chunks)
    wire_sse_events = len(events)

    issues: list[str] = []
    frames_seen: list[int] = []
    unique_frames_seen: set[int] = set()
    missing_frames = 0
    duplicate_frames = 0
    out_of_order_frames = 0
    expected_next = 0
    pending_text = ""
    full_text_parts: list[str] = []
    reasoning_parts: list[str] = []
    reasoning_markers: list[int] = []

    first_valid_text_us: int | None = None
    first_valid_text_event_idx: int | None = None
    first_reasoning_us: int | None = None
    first_tool_delta_us: int | None = None
    role_only_events = 0

    tool_calls_state: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None
    saw_finish_reason = False
    saw_done = False
    trailing_after_done = False
    usage_prompt: int | None = None
    usage_completion: int | None = None
    saw_usage = False

    def _on_frame(n: int) -> None:
        nonlocal expected_next, missing_frames, duplicate_frames, out_of_order_frames
        frames_seen.append(n)
        if n == expected_next:
            unique_frames_seen.add(n)
            expected_next += 1
        elif n > expected_next:
            missing_frames += n - expected_next
            unique_frames_seen.add(n)
            expected_next = n + 1
        elif n == expected_next - 1:
            duplicate_frames += 1
        else:
            out_of_order_frames += 1

    for ev_idx, (ts_us, _ev_name, data, _raw_len) in enumerate(events):
        trimmed = data.strip()
        if saw_done:
            if trimmed:
                trailing_after_done = True
            continue
        if trimmed == "[DONE]":
            saw_done = True
            continue
        try:
            obj = json.loads(trimmed)
        except json.JSONDecodeError:
            issues.append(f"invalid_json_event:{ev_idx}")
            continue
        if not isinstance(obj, dict):
            issues.append(f"non_object_event:{ev_idx}")
            continue
        if obj.get("error") is not None:
            issues.append(f"stream_error_event:{ev_idx}")
            continue

        usage = obj.get("usage")
        if isinstance(usage, dict) and usage:
            saw_usage = True
            if isinstance(usage.get("prompt_tokens"), int):
                usage_prompt = int(usage["prompt_tokens"])
            if isinstance(usage.get("completion_tokens"), int):
                usage_completion = int(usage["completion_tokens"])

        choices = obj.get("choices") or []
        if not choices:
            continue
        choice = choices[0] if isinstance(choices[0], dict) else {}
        fr = choice.get("finish_reason")
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            delta = {}

        content = delta.get("content")
        reasoning = (
            delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
        )
        tcs = delta.get("tool_calls")

        has_text = isinstance(content, str) and len(content) > 0
        has_reasoning = isinstance(reasoning, str) and len(reasoning) > 0
        has_tools = isinstance(tcs, list) and len(tcs) > 0

        if saw_finish_reason and (has_text or has_reasoning or has_tools):
            issues.append("content_after_finish_reason")

        if isinstance(fr, str) and fr:
            if saw_finish_reason:
                issues.append(f"duplicate_finish_reason:{fr}")
            else:
                saw_finish_reason = True
                finish_reason = fr

        if not has_text and not has_reasoning and not has_tools and delta.get("role"):
            role_only_events += 1

        if has_reasoning:
            if first_reasoning_us is None:
                first_reasoning_us = ts_us
            reasoning_parts.append(reasoning)
            for m in _REASONING_MARKER_RE.finditer(reasoning):
                reasoning_markers.append(int(m.group(1)))

        if has_text:
            full_text_parts.append(content)
            before_count = len(frames_seen)
            pending_text = _consume_numbered_markers(pending_text + content, on_frame=_on_frame)
            if first_valid_text_us is None and (
                len(frames_seen) > before_count or (expected_frames is None and content.strip())
            ):
                first_valid_text_us = ts_us
                first_valid_text_event_idx = ev_idx

        if has_tools:
            for tc in tcs:
                if not isinstance(tc, dict):
                    issues.append(f"malformed_tool_delta:{ev_idx}")
                    continue
                t_idx = tc.get("index", 0)
                if not isinstance(t_idx, int) or isinstance(t_idx, bool):
                    issues.append(f"invalid_tool_index:{t_idx!r}")
                    continue
                state = tool_calls_state.setdefault(
                    t_idx, {"index": t_idx, "id": "", "name": "", "raw_args": []}
                )
                if isinstance(tc.get("id"), str) and tc["id"] and not state["id"]:
                    state["id"] = tc["id"]
                fn = tc.get("function") or {}
                if isinstance(fn, dict):
                    if isinstance(fn.get("name"), str) and fn["name"] and not state["name"]:
                        state["name"] = fn["name"]
                    arg_part = fn.get("arguments")
                    if isinstance(arg_part, dict):
                        arg_part = json.dumps(arg_part)
                    if isinstance(arg_part, str) and arg_part:
                        if first_tool_delta_us is None:
                            first_tool_delta_us = ts_us
                        state["raw_args"].append(arg_part)
                if first_tool_delta_us is None and (state["id"] or state["name"]):
                    # Only treat argument or named tool start as tool delta; wait for args if present
                    pass

    # Finalize tool calls and validate JSON completeness.
    tool_calls_out: list[dict[str, Any]] = []
    for t_idx in sorted(tool_calls_state):
        st = tool_calls_state[t_idx]
        raw_args = "".join(st["raw_args"])
        complete, parsed = is_complete_json_object(raw_args)
        tool_calls_out.append(
            {
                "index": t_idx,
                "id": st["id"],
                "name": st["name"],
                "raw_arguments": raw_args,
                "parsed_arguments": parsed,
                "arguments_complete": complete,
                "fragment_count": len(st["raw_args"]),
            }
        )
        if not complete:
            issues.append(f"incomplete_tool_arguments:index={t_idx}")
        if not st["id"]:
            issues.append(f"missing_tool_id:index={t_idx}")
        if not st["name"]:
            issues.append(f"missing_tool_name:index={t_idx}")
        if expected_tool_name and st["name"] != expected_tool_name:
            issues.append(f"tool_name_mismatch:expected={expected_tool_name},got={st['name']}")

    if not saw_done:
        issues.append("missing_done_marker")
    if trailing_after_done:
        issues.append("trailing_data_after_done")
    if pending_text:
        issues.append(f"dangling_marker_fragment:{pending_text!r}")
    if missing_frames > 0:
        issues.append(f"missing_frames:{missing_frames}")
    if duplicate_frames > 0:
        issues.append(f"duplicate_frames:{duplicate_frames}")
    if out_of_order_frames > 0:
        issues.append(f"out_of_order_frames:{out_of_order_frames}")
    logical_frames = len(unique_frames_seen)
    if expected_frames is not None and (
        logical_frames != expected_frames or expected_next != expected_frames
    ):
        issues.append(
            f"frame_count_mismatch:seen={logical_frames},next={expected_next},expected={expected_frames}"
        )
    if expect_tool_calls:
        if not tool_calls_out:
            issues.append("missing_tool_calls")
        elif expected_tool_count is not None and len(tool_calls_out) != expected_tool_count:
            issues.append(
                f"tool_call_count_mismatch:expected={expected_tool_count},got={len(tool_calls_out)}"
            )
    if expected_reasoning_frames > 0:
        if len(reasoning_markers) != expected_reasoning_frames:
            issues.append(
                f"reasoning_frame_mismatch:seen={len(reasoning_markers)},expected={expected_reasoning_frames}"
            )
        elif reasoning_markers != list(range(expected_reasoning_frames)):
            issues.append("reasoning_out_of_order")
    if expected_finish_reason is not None and finish_reason != expected_finish_reason:
        issues.append(
            f"finish_reason_mismatch:expected={expected_finish_reason},got={finish_reason}"
        )
    if require_usage:
        if not saw_usage:
            issues.append("missing_usage")
        else:
            if expected_prompt_tokens is not None and usage_prompt != expected_prompt_tokens:
                issues.append(
                    f"prompt_tokens_mismatch:expected={expected_prompt_tokens},got={usage_prompt}"
                )
            if (
                expected_completion_tokens is not None
                and usage_completion != expected_completion_tokens
            ):
                issues.append(
                    f"completion_tokens_mismatch:expected={expected_completion_tokens},got={usage_completion}"
                )

    return {
        "protocol": "chat",
        "ok": len(issues) == 0,
        "issues": issues,
        "wire_sse_events": wire_sse_events,
        "wire_bytes": wire_bytes,
        "role_only_events": role_only_events,
        "logical_content_frames": logical_frames,
        "raw_markers_seen": len(frames_seen),
        "frames_seen": frames_seen,
        "missing_frames": missing_frames,
        "duplicate_frames": duplicate_frames,
        "out_of_order_frames": out_of_order_frames,
        "first_valid_text_us": first_valid_text_us,
        "first_valid_text_event_idx": first_valid_text_event_idx,
        "first_reasoning_us": first_reasoning_us,
        "reasoning_frames": len(reasoning_markers),
        "reasoning_text": "".join(reasoning_parts),
        "first_tool_delta_us": first_tool_delta_us,
        "tool_calls": tool_calls_out,
        "full_text": "".join(full_text_parts),
        "finish_reason": finish_reason,
        "saw_done": saw_done,
        "trailing_after_stop": trailing_after_done,
        "saw_usage": saw_usage,
        "usage": {
            "prompt_tokens": usage_prompt,
            "completion_tokens": usage_completion,
        },
    }


def validate_messages_sse_stream(
    chunks: Sequence[bytes | tuple[int, bytes]],
    *,
    expected_frames: int | None = None,
    expected_input_tokens: int | None = 16,
    expected_output_tokens: int | None = None,
    expected_stop_reason: str | None = "end_turn",
    expect_tool_calls: bool = False,
    expected_tool_count: int | None = None,
    expected_tool_name: str | None = None,
    expected_reasoning_frames: int = 0,
    require_usage: bool = True,
) -> dict[str, Any]:
    """Validate an Anthropic Messages SSE stream with strict block lifecycle & content checks."""
    wire_bytes = sum(len(item[1] if isinstance(item, tuple) else item) for item in chunks)
    events = _parse_sse_events(chunks)
    wire_sse_events = len(events)

    issues: list[str] = []
    frames_seen: list[int] = []
    unique_frames_seen: set[int] = set()
    missing_frames = 0
    duplicate_frames = 0
    out_of_order_frames = 0
    expected_next = 0
    pending_text = ""
    full_text_parts: list[str] = []
    reasoning_parts: list[str] = []
    reasoning_markers: list[int] = []

    first_valid_text_us: int | None = None
    first_valid_text_event_idx: int | None = None
    first_reasoning_us: int | None = None
    first_tool_delta_us: int | None = None

    saw_message_start = False
    saw_message_delta = False
    saw_message_stop = False
    trailing_after_stop = False
    stop_reason: str | None = None

    open_block_idx: int | None = None
    open_block_type: str | None = None
    expected_next_block_idx = 0
    block_order: list[str] = []
    tool_blocks: dict[int, dict[str, Any]] = {}

    # Track message_start seed separately from terminal message_delta usage!
    start_input_tokens: int | None = None
    usage_input: int | None = None
    usage_output: int | None = None
    saw_terminal_usage = False

    def _on_frame(n: int) -> None:
        nonlocal expected_next, missing_frames, duplicate_frames, out_of_order_frames
        frames_seen.append(n)
        if n == expected_next:
            unique_frames_seen.add(n)
            expected_next += 1
        elif n > expected_next:
            missing_frames += n - expected_next
            unique_frames_seen.add(n)
            expected_next = n + 1
        elif n == expected_next - 1:
            duplicate_frames += 1
        else:
            out_of_order_frames += 1

    for ev_idx, (ts_us, ev_name, data, _raw_len) in enumerate(events):
        trimmed = data.strip()
        if saw_message_stop:
            if trimmed:
                trailing_after_stop = True
            continue
        try:
            obj = json.loads(trimmed)
        except json.JSONDecodeError:
            issues.append(f"invalid_json_event:{ev_idx}")
            continue
        if not isinstance(obj, dict):
            issues.append(f"non_object_event:{ev_idx}")
            continue
        if obj.get("error") is not None:
            issues.append(f"stream_error_event:{ev_idx}")
            continue
        ev_type = str(obj.get("type") or ev_name or "")
        if ev_name and obj.get("type") and ev_name != obj.get("type"):
            issues.append(f"event_type_mismatch:{ev_name}!={obj.get('type')}")

        if ev_type == "ping":
            continue
        if ev_type == "error":
            err_obj = obj.get("error") or {}
            issues.append(f"stream_error_event:{err_obj.get('type', 'unknown')}")
            continue

        if ev_type == "message_start":
            if saw_message_start:
                issues.append("duplicate_message_start")
            saw_message_start = True
            msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            u = msg_obj.get("usage") if isinstance(msg_obj.get("usage"), dict) else {}
            if isinstance(u.get("input_tokens"), int):
                start_input_tokens = int(u["input_tokens"])
            continue

        if not saw_message_start:
            issues.append(f"event_before_message_start:{ev_type}")

        if ev_type == "content_block_start":
            if saw_message_delta:
                issues.append("event_after_message_delta:content_block_start")
            b_idx = obj.get("index")
            cb = obj.get("content_block") if isinstance(obj.get("content_block"), dict) else {}
            b_type = str(cb.get("type") or "")
            if open_block_idx is not None:
                issues.append(f"overlapping_content_block:open={open_block_idx},new={b_idx}")
            if b_idx != expected_next_block_idx:
                issues.append(
                    f"block_index_out_of_order:expected={expected_next_block_idx},got={b_idx}"
                )
            if isinstance(b_idx, int):
                open_block_idx = b_idx
                open_block_type = b_type
                expected_next_block_idx = b_idx + 1
                block_order.append(b_type)
                if b_type == "tool_use":
                    tool_blocks[b_idx] = {
                        "index": b_idx,
                        "id": str(cb.get("id") or ""),
                        "name": str(cb.get("name") or ""),
                        "raw_args": [],
                    }
            continue

        if ev_type == "content_block_delta":
            if saw_message_delta:
                issues.append("event_after_message_delta:content_block_delta")
            b_idx = obj.get("index")
            if open_block_idx is None or b_idx != open_block_idx:
                issues.append(f"delta_for_closed_or_wrong_block:open={open_block_idx},got={b_idx}")
            delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
            d_type = str(delta.get("type") or "")
            if d_type == "text_delta":
                if open_block_type not in (None, "text"):
                    issues.append(f"text_delta_in_{open_block_type}_block")
                text = delta.get("text")
                if isinstance(text, str) and text:
                    full_text_parts.append(text)
                    before_count = len(frames_seen)
                    pending_text = _consume_numbered_markers(
                        pending_text + text, on_frame=_on_frame
                    )
                    if first_valid_text_us is None and (
                        len(frames_seen) > before_count
                        or (expected_frames is None and text.strip())
                    ):
                        first_valid_text_us = ts_us
                        first_valid_text_event_idx = ev_idx
            elif d_type == "thinking_delta":
                if open_block_type not in (None, "thinking"):
                    issues.append(f"thinking_delta_in_{open_block_type}_block")
                thinking = delta.get("thinking")
                if isinstance(thinking, str) and thinking:
                    if first_reasoning_us is None:
                        first_reasoning_us = ts_us
                    reasoning_parts.append(thinking)
                    for m in _REASONING_MARKER_RE.finditer(thinking):
                        reasoning_markers.append(int(m.group(1)))
            elif d_type == "input_json_delta":
                if open_block_type not in (None, "tool_use"):
                    issues.append(f"input_json_delta_in_{open_block_type}_block")
                pjson = delta.get("partial_json")
                if isinstance(pjson, str) and pjson:
                    if first_tool_delta_us is None:
                        first_tool_delta_us = ts_us
                    if isinstance(b_idx, int) and b_idx in tool_blocks:
                        tool_blocks[b_idx]["raw_args"].append(pjson)
            continue

        if ev_type == "content_block_stop":
            if saw_message_delta:
                issues.append("event_after_message_delta:content_block_stop")
            b_idx = obj.get("index")
            if open_block_idx is None or b_idx != open_block_idx:
                issues.append(f"block_stop_mismatch:open={open_block_idx},got={b_idx}")
            else:
                open_block_idx = None
                open_block_type = None
            continue

        if ev_type == "message_delta":
            if saw_message_delta:
                issues.append("duplicate_message_delta")
            if open_block_idx is not None:
                issues.append(f"unclosed_block_before_message_delta:{open_block_idx}")
            saw_message_delta = True
            delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
            sr = delta.get("stop_reason")
            if isinstance(sr, str) and sr:
                stop_reason = sr
            u = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            if u:
                saw_terminal_usage = True
                if isinstance(u.get("input_tokens"), int):
                    usage_input = int(u["input_tokens"])
                if isinstance(u.get("output_tokens"), int):
                    usage_output = int(u["output_tokens"])
            continue

        if ev_type == "message_stop":
            if open_block_idx is not None:
                issues.append(f"unclosed_block_before_message_stop:{open_block_idx}")
            if not saw_message_delta:
                issues.append("message_stop_without_message_delta")
            saw_message_stop = True
            continue

    # Finalize tool blocks and validate JSON completeness.
    tool_calls_out: list[dict[str, Any]] = []
    for b_idx in sorted(tool_blocks):
        st = tool_blocks[b_idx]
        raw_args = "".join(st["raw_args"])
        complete, parsed = is_complete_json_object(raw_args)
        tool_calls_out.append(
            {
                "index": b_idx,
                "id": st["id"],
                "name": st["name"],
                "raw_arguments": raw_args,
                "parsed_arguments": parsed,
                "arguments_complete": complete,
                "fragment_count": len(st["raw_args"]),
            }
        )
        if not complete:
            issues.append(f"incomplete_tool_arguments:index={b_idx}")
        if not st["id"]:
            issues.append(f"missing_tool_id:index={b_idx}")
        if not st["name"]:
            issues.append(f"missing_tool_name:index={b_idx}")
        if expected_tool_name and st["name"] != expected_tool_name:
            issues.append(f"tool_name_mismatch:expected={expected_tool_name},got={st['name']}")

    if not saw_message_start:
        issues.append("missing_message_start")
    if open_block_idx is not None:
        issues.append(f"unclosed_content_block:{open_block_idx}")
    if not saw_message_delta:
        issues.append("missing_message_delta")
    if not saw_message_stop:
        issues.append("missing_message_stop")
    if trailing_after_stop:
        issues.append("trailing_data_after_message_stop")
    if pending_text:
        issues.append(f"dangling_marker_fragment:{pending_text!r}")
    if missing_frames > 0:
        issues.append(f"missing_frames:{missing_frames}")
    if duplicate_frames > 0:
        issues.append(f"duplicate_frames:{duplicate_frames}")
    if out_of_order_frames > 0:
        issues.append(f"out_of_order_frames:{out_of_order_frames}")
    logical_frames = len(unique_frames_seen)
    if expected_frames is not None and (
        logical_frames != expected_frames or expected_next != expected_frames
    ):
        issues.append(
            f"frame_count_mismatch:seen={logical_frames},next={expected_next},expected={expected_frames}"
        )
    if expect_tool_calls:
        if not tool_calls_out:
            issues.append("missing_tool_calls")
        elif expected_tool_count is not None and len(tool_calls_out) != expected_tool_count:
            issues.append(
                f"tool_call_count_mismatch:expected={expected_tool_count},got={len(tool_calls_out)}"
            )
    if expected_reasoning_frames > 0:
        if len(reasoning_markers) != expected_reasoning_frames:
            issues.append(
                f"reasoning_frame_mismatch:seen={len(reasoning_markers)},expected={expected_reasoning_frames}"
            )
        elif reasoning_markers != list(range(expected_reasoning_frames)):
            issues.append("reasoning_out_of_order")
        if "thinking" not in block_order:
            issues.append("missing_thinking_block")
    if expected_stop_reason is not None and stop_reason != expected_stop_reason:
        issues.append(f"stop_reason_mismatch:expected={expected_stop_reason},got={stop_reason}")
    if require_usage:
        if not saw_terminal_usage:
            issues.append("missing_terminal_usage")
        else:
            eff_in = usage_input if usage_input is not None else start_input_tokens
            if expected_input_tokens is not None and eff_in != expected_input_tokens:
                issues.append(
                    f"input_tokens_mismatch:expected={expected_input_tokens},got={eff_in}"
                )
            if expected_output_tokens is not None and usage_output != expected_output_tokens:
                issues.append(
                    f"output_tokens_mismatch:expected={expected_output_tokens},got={usage_output}"
                )

    eff_input = usage_input if usage_input is not None else start_input_tokens
    return {
        "protocol": "messages",
        "ok": len(issues) == 0,
        "issues": issues,
        "wire_sse_events": wire_sse_events,
        "wire_bytes": wire_bytes,
        "logical_content_frames": logical_frames,
        "raw_markers_seen": len(frames_seen),
        "frames_seen": frames_seen,
        "missing_frames": missing_frames,
        "duplicate_frames": duplicate_frames,
        "out_of_order_frames": out_of_order_frames,
        "first_valid_text_us": first_valid_text_us,
        "first_valid_text_event_idx": first_valid_text_event_idx,
        "first_reasoning_us": first_reasoning_us,
        "reasoning_frames": len(reasoning_markers),
        "reasoning_text": "".join(reasoning_parts),
        "first_tool_delta_us": first_tool_delta_us,
        "tool_calls": tool_calls_out,
        "full_text": "".join(full_text_parts),
        "block_order": block_order,
        "stop_reason": stop_reason,
        "saw_message_start": saw_message_start,
        "saw_message_delta": saw_message_delta,
        "saw_message_stop": saw_message_stop,
        "trailing_after_stop": trailing_after_stop,
        "saw_usage": saw_terminal_usage,
        "start_input_tokens_seed": start_input_tokens,
        "usage": {
            "prompt_tokens": eff_input,
            "completion_tokens": usage_output,
            "input_tokens": eff_input,
            "output_tokens": usage_output,
        },
    }


def validate_chat_json_response(
    payload: Mapping[str, Any],
    *,
    expected_text: str | None = "[000000]",
    expected_prompt_tokens: int | None = 16,
    expected_completion_tokens: int | None = 1,
    expected_finish_reason: str | None = "stop",
    expect_tool_calls: bool = False,
    expected_tool_count: int | None = None,
    expected_tool_name: str | None = None,
) -> dict[str, Any]:
    """Validate a non-streaming OpenAI Chat Completions JSON response."""
    issues: list[str] = []
    choices = payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        issues.append("invalid_choices")
        choice: dict[str, Any] = {}
    else:
        choice = choices[0]
    msg = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    text = msg.get("content") if isinstance(msg.get("content"), str) else ""
    finish_reason = choice.get("finish_reason")
    if expected_finish_reason is not None and finish_reason != expected_finish_reason:
        issues.append(
            f"finish_reason_mismatch:expected={expected_finish_reason},got={finish_reason}"
        )
    if expected_text is not None and text != expected_text:
        issues.append(f"content_mismatch:expected={expected_text!r},got={text!r}")

    tool_calls_out: list[dict[str, Any]] = []
    for idx, tc in enumerate(msg.get("tool_calls") or ()):
        if not isinstance(tc, dict):
            issues.append(f"malformed_tool_call:{idx}")
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            raw_args = json.dumps(raw_args)
        complete, parsed = is_complete_json_object(raw_args or "")
        name = str(fn.get("name") or "")
        tool_calls_out.append(
            {
                "index": idx,
                "id": str(tc.get("id") or ""),
                "name": name,
                "raw_arguments": raw_args or "",
                "parsed_arguments": parsed,
                "arguments_complete": complete,
            }
        )
        if not complete:
            issues.append(f"incomplete_tool_arguments:index={idx}")
        if expected_tool_name and name != expected_tool_name:
            issues.append(f"tool_name_mismatch:expected={expected_tool_name},got={name}")
    if expect_tool_calls:
        if not tool_calls_out:
            issues.append("missing_tool_calls")
        elif expected_tool_count is not None and len(tool_calls_out) != expected_tool_count:
            issues.append(
                f"tool_call_count_mismatch:expected={expected_tool_count},got={len(tool_calls_out)}"
            )

    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
    p_tok = usage.get("prompt_tokens") if usage else None
    c_tok = usage.get("completion_tokens") if usage else None
    if expected_prompt_tokens is not None and p_tok != expected_prompt_tokens:
        issues.append(f"prompt_tokens_mismatch:expected={expected_prompt_tokens},got={p_tok}")
    if expected_completion_tokens is not None and c_tok != expected_completion_tokens:
        issues.append(
            f"completion_tokens_mismatch:expected={expected_completion_tokens},got={c_tok}"
        )

    return {
        "protocol": "chat",
        "ok": len(issues) == 0,
        "issues": issues,
        "full_text": text,
        "finish_reason": finish_reason,
        "tool_calls": tool_calls_out,
        "usage": {"prompt_tokens": p_tok, "completion_tokens": c_tok},
    }


def validate_messages_json_response(
    payload: Mapping[str, Any],
    *,
    expected_text: str | None = "[000000]",
    expected_input_tokens: int | None = 16,
    expected_output_tokens: int | None = 1,
    expected_stop_reason: str | None = "end_turn",
    expect_tool_calls: bool = False,
    expected_tool_count: int | None = None,
    expected_tool_name: str | None = None,
) -> dict[str, Any]:
    """Validate a non-streaming Anthropic Messages JSON response."""
    issues: list[str] = []
    if payload.get("type") != "message":
        issues.append(f"invalid_type:{payload.get('type')!r}")
    if payload.get("role") != "assistant":
        issues.append(f"invalid_role:{payload.get('role')!r}")
    stop_reason = payload.get("stop_reason")
    if expected_stop_reason is not None and stop_reason != expected_stop_reason:
        issues.append(f"stop_reason_mismatch:expected={expected_stop_reason},got={stop_reason}")

    content_blocks = payload.get("content")
    if not isinstance(content_blocks, list):
        issues.append("missing_content_blocks")
        content_blocks = []
    text_parts: list[str] = []
    tool_calls_out: list[dict[str, Any]] = []
    for idx, block in enumerate(content_blocks):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif btype == "tool_use":
            inp = block.get("input")
            complete = isinstance(inp, dict)
            name = str(block.get("name") or "")
            tool_calls_out.append(
                {
                    "index": idx,
                    "id": str(block.get("id") or ""),
                    "name": name,
                    "parsed_arguments": inp if complete else None,
                    "arguments_complete": complete,
                }
            )
            if not complete:
                issues.append(f"incomplete_tool_arguments:index={idx}")
            if expected_tool_name and name != expected_tool_name:
                issues.append(f"tool_name_mismatch:expected={expected_tool_name},got={name}")

    full_text = "".join(text_parts)
    if expected_text is not None and full_text != expected_text:
        issues.append(f"content_mismatch:expected={expected_text!r},got={full_text!r}")
    if expect_tool_calls:
        if not tool_calls_out:
            issues.append("missing_tool_calls")
        elif expected_tool_count is not None and len(tool_calls_out) != expected_tool_count:
            issues.append(
                f"tool_call_count_mismatch:expected={expected_tool_count},got={len(tool_calls_out)}"
            )

    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
    in_tok = usage.get("input_tokens") if usage else None
    out_tok = usage.get("output_tokens") if usage else None
    if expected_input_tokens is not None and in_tok != expected_input_tokens:
        issues.append(f"input_tokens_mismatch:expected={expected_input_tokens},got={in_tok}")
    if expected_output_tokens is not None and out_tok != expected_output_tokens:
        issues.append(f"output_tokens_mismatch:expected={expected_output_tokens},got={out_tok}")

    return {
        "protocol": "messages",
        "ok": len(issues) == 0,
        "issues": issues,
        "full_text": full_text,
        "stop_reason": stop_reason,
        "tool_calls": tool_calls_out,
        "usage": {
            "prompt_tokens": in_tok,
            "completion_tokens": out_tok,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
        },
    }


# ---------------------------------------------------------------------------
# Cross-protocol parity & context overhead comparison helpers
# ---------------------------------------------------------------------------


def compare_protocol_parity(
    *,
    chat_result: Mapping[str, Any],
    messages_result: Mapping[str, Any],
    chat_cost_micro_usd: int | None = None,
    messages_cost_micro_usd: int | None = None,
    messages_translation_verified: bool | None = None,
) -> dict[str, Any]:
    """Compare Chat vs Messages results on identical synthetic content for strict parity."""
    discrepancies: list[str] = []
    if not chat_result.get("ok"):
        discrepancies.append(f"chat_not_ok:{chat_result.get('issues')}")
    if not messages_result.get("ok"):
        discrepancies.append(f"messages_not_ok:{messages_result.get('issues')}")

    if chat_result.get("full_text") != messages_result.get("full_text"):
        discrepancies.append("full_text_mismatch")
    if chat_result.get("frames_seen") != messages_result.get("frames_seen"):
        discrepancies.append("frame_sequence_mismatch")

    c_u = chat_result.get("usage") or {}
    m_u = messages_result.get("usage") or {}
    if c_u.get("prompt_tokens") != m_u.get("prompt_tokens"):
        discrepancies.append(
            f"prompt_tokens_parity_mismatch:chat={c_u.get('prompt_tokens')},messages={m_u.get('prompt_tokens')}"
        )
    if c_u.get("completion_tokens") != m_u.get("completion_tokens"):
        discrepancies.append(
            f"completion_tokens_parity_mismatch:chat={c_u.get('completion_tokens')},messages={m_u.get('completion_tokens')}"
        )

    if (
        chat_cost_micro_usd is not None or messages_cost_micro_usd is not None
    ) and chat_cost_micro_usd != messages_cost_micro_usd:
        discrepancies.append(
            f"cost_parity_mismatch:chat={chat_cost_micro_usd},messages={messages_cost_micro_usd}"
        )

    if messages_translation_verified is False:
        discrepancies.append("messages_translation_path_unverified")

    c_ev = chat_result.get("wire_sse_events")
    m_ev = messages_result.get("wire_sse_events")
    c_b = chat_result.get("wire_bytes")
    m_b = messages_result.get("wire_bytes")

    return {
        "parity_pass": len(discrepancies) == 0,
        "discrepancies": discrepancies,
        "translation_verified": messages_translation_verified,
        "logical_frames": {
            "chat": chat_result.get("logical_content_frames"),
            "messages": messages_result.get("logical_content_frames"),
        },
        "usage": {
            "chat": {
                "prompt_tokens": c_u.get("prompt_tokens"),
                "completion_tokens": c_u.get("completion_tokens"),
            },
            "messages": {
                "input_tokens": m_u.get("prompt_tokens"),
                "output_tokens": m_u.get("completion_tokens"),
            },
        },
        "cost_micro_usd": {
            "chat": chat_cost_micro_usd,
            "messages": messages_cost_micro_usd,
        },
        "wire_overhead": {
            "chat_sse_events": c_ev,
            "messages_sse_events": m_ev,
            "sse_events_delta": (m_ev - c_ev)
            if isinstance(c_ev, int) and isinstance(m_ev, int)
            else None,
            "chat_wire_bytes": c_b,
            "messages_wire_bytes": m_b,
            "wire_bytes_delta": (m_b - c_b)
            if isinstance(c_b, int) and isinstance(m_b, int)
            else None,
        },
    }


def summarize_context_overhead(
    entries: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Summarize short-vs-long context overhead (1 KiB vs 100 KiB vs 300 KiB) per protocol."""
    by_proto: dict[str, dict[str, Mapping[str, Any]]] = {}
    for item in entries:
        proto = str(item.get("protocol", "chat"))
        prof = str(item.get("input_profile", "custom"))
        by_proto.setdefault(proto, {})[prof] = item

    comparisons: list[dict[str, Any]] = []
    for proto, prof_map in sorted(by_proto.items()):
        base = prof_map.get("short_en_1k")
        for prof in ("short_en_1k", "zh_multi_turn_100k", "long_tools_300k"):
            cur = prof_map.get(prof)
            if cur is None:
                continue
            lat_ms = cur.get("latency_ms")
            base_lat = base.get("latency_ms") if base else None
            delta_ms = (
                round(float(lat_ms) - float(base_lat), 3)
                if isinstance(lat_ms, (int, float)) and isinstance(base_lat, (int, float))
                else None
            )
            ratio = (
                round(float(lat_ms) / float(base_lat), 3)
                if isinstance(lat_ms, (int, float))
                and isinstance(base_lat, (int, float))
                and float(base_lat) > 0
                else None
            )
            comparisons.append(
                {
                    "protocol": proto,
                    "input_profile": prof,
                    "content_utf8_bytes": cur.get("content_utf8_bytes"),
                    "serialized_request_bytes": cur.get("serialized_request_bytes"),
                    "estimated_tokens": cur.get("estimated_tokens"),
                    "latency_ms": lat_ms,
                    "vs_short_en_1k_delta_ms": delta_ms,
                    "vs_short_en_1k_ratio": ratio,
                    "store_full_content": cur.get("store_full_content", False),
                }
            )
    return {"profiles": comparisons}
