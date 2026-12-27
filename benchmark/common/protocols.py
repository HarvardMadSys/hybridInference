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


def _build_multiturn(
    *,
    system: str,
    tag: str,
    target_bytes: int,
    turns: int,
    unit_u: str,
    unit_a: str,
    u_fmt: str,
    a_fmt: str,
    final_fmt: str,
    tools: list[dict[str, Any]],
) -> list[dict[str, str]]:
    tools_bytes = len(json.dumps(tools, ensure_ascii=False).encode("utf-8")) if tools else 0
    tag_bytes = len(tag.encode("utf-8")) + 1
    body_budget = max(1024, target_bytes - len(system.encode("utf-8")) - tools_bytes - tag_bytes)
    per_msg = max(64, body_budget // ((turns * 2) + 1))
    messages: list[dict[str, str]] = []
    for turn in range(turns):
        up, ap = u_fmt.format(turn + 1), a_fmt.format(turn + 1)
        messages.append(
            {
                "role": "user",
                "content": up
                + _repeat_to_utf8_bytes(unit_u, max(16, per_msg - len(up.encode("utf-8")))),
            }
        )
        messages.append(
            {
                "role": "assistant",
                "content": ap
                + _repeat_to_utf8_bytes(unit_a, max(16, per_msg - len(ap.encode("utf-8")))),
            }
        )
    fp = final_fmt.format(tag=tag)
    used = (
        len(system.encode("utf-8"))
        + tools_bytes
        + sum(len(m["content"].encode("utf-8")) for m in messages)
    )
    rem = max(64, target_bytes - used - len(fp.encode("utf-8")))
    messages.append({"role": "user", "content": fp + _repeat_to_utf8_bytes(unit_u, rem)})
    return messages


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
        pad = _repeat_to_utf8_bytes(unit, max(0, prompt_bytes - len(tag.encode("utf-8")) - 1))
        return (
            None,
            [{"role": "user", "content": f"{tag} {pad}".strip()}],
            [],
            f"custom ({prompt_bytes} B)",
        )

    spec = _INPUT_PROFILE_TARGETS[profile]
    target_bytes = int(spec["target_utf8_bytes"])
    if profile == "short_en_1k":
        system = "You are a concise gateway benchmark assistant."
        unit = (
            "Synthetic English short chat turn for cross-protocol translation parity, "
            "ordering verification, and usage accounting. "
        )
        rem = max(32, target_bytes - len(system.encode("utf-8")) - len(tag.encode("utf-8")) - 1)
        return (
            system,
            [{"role": "user", "content": f"{tag} {_repeat_to_utf8_bytes(unit, rem)}"}],
            [],
            spec["description"],
        )

    if profile == "zh_multi_turn_100k":
        system = "你是混合推理网关基准测试助手，请严格保持多轮中文对话上下文并输出编号内容。"  # noqa: RUF001
        messages = _build_multiturn(
            system=system,
            tag=tag,
            target_bytes=target_bytes,
            turns=int(spec["turns"]),
            unit_u="用户多轮中文上下文测试语料：网关需要验证高并发流式转发、字节统计、账单核算与跨协议一致性。",  # noqa: RUF001
            unit_a="助手历史回复摘要：已完成前序分片检查、首帧计时配对、日志落库与预算预留核验。",  # noqa: RUF001
            u_fmt="第{}轮提问：",  # noqa: RUF001
            a_fmt="第{}轮回答：",  # noqa: RUF001
            final_fmt="{tag} 最终轮请求：",  # noqa: RUF001
            tools=[],
        )
        return system, messages, [], spec["description"]

    system = (
        "You are a long-context coding and tool-use benchmark assistant. "
        "Inspect the multi-turn technical transcript and tool schemas carefully."
    )
    tools = _synthetic_tool_definitions(int(spec["tools"]))
    messages = _build_multiturn(
        system=system,
        tag=tag,
        target_bytes=target_bytes,
        turns=int(spec["turns"]),
        unit_u=(
            "Long-context benchmark transcript chunk discussing gateway streaming translation, "
            "SSE block ordering, tool argument reassembly, and PostgreSQL spend reconciliation. "
            "长上下文混合语料补充用于校验大请求序列化与分词开销。"
        ),
        unit_a=(
            "Acknowledged previous inspection turn: verified frame sequence integrity, "
            "tool schema validation, usage parity, and zero leaked reservations. "
        ),
        u_fmt="[turn-{:02d}-user] ",
        a_fmt="[turn-{:02d}-assistant] ",
        final_fmt="{tag} [final-turn] ",
        tools=tools,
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


def _is_valid_error_payload(protocol: str, obj: Mapping[str, Any]) -> bool:
    """Return True iff *obj* carries a well-formed in-band gateway SSE error payload."""
    err = obj.get("error")
    if not isinstance(err, dict):
        return False
    msg = err.get("message")
    if not isinstance(msg, str) or not msg.strip():
        return False
    if protocol == "messages":
        err_type = err.get("type")
        return obj.get("type") == "error" and isinstance(err_type, str) and bool(err_type.strip())
    return True


class SSEStreamChecker:
    """Lightweight known-Mock SSE checker backed by ``serving.servers.sse.SSEParser``.

    Reuses the gateway's incremental SSE framer instead of a custom line parser,
    fails closed on truncated/unterminated EOF frames, and serves both incremental
    disconnect-prefix tracking (``stop_at_frames=N``) and complete stream checks.
    """

    def __init__(
        self,
        protocol: str,
        *,
        expected_frames: int | None = None,
        stop_at_frames: int | None = None,
    ) -> None:
        from serving.servers.sse import SSEParser

        self.protocol = validate_protocol_name(protocol)
        self.expected_frames = expected_frames
        self.stop_at_frames = stop_at_frames
        self._parser = SSEParser()
        self.issues: list[str] = []
        self.wire_sse_events = 0
        self.wire_bytes = 0
        self.frames_seen: list[int] = []
        self.unique_frames: set[int] = set()
        self.expected_next = 0
        self.duplicate_frames = 0
        self.out_of_order_frames = 0
        self.missing_frames = 0
        self.reached_target = False
        self.pending_text = ""
        self.full_text_parts: list[str] = []
        self.reasoning_markers: list[int] = []
        self.first_valid_text_us: int | None = None
        self.first_valid_text_event_idx: int | None = None
        self.first_reasoning_us: int | None = None
        self.first_reasoning_event_idx: int | None = None
        self.last_reasoning_event_idx: int | None = None
        self.first_tool_delta_us: int | None = None
        self.role_only_events = 0
        self.tool_state: dict[int, dict[str, Any]] = {}
        self.stop_reason: str | None = None
        self.saw_stop_reason = False
        self.saw_terminal = False
        self.saw_message_start = False
        self.saw_message_delta = False
        self.trailing_after_stop = False
        self.open_block: tuple[int, str] | None = None
        self.next_block_idx = 0
        self.block_order: list[str] = []
        self.start_input_seed: int | None = None
        self.usage_prompt: int | None = None
        self.usage_completion: int | None = None
        self.saw_usage = False

    @property
    def stopped(self) -> bool:
        """Return whether prefix-mode tracking has reached its target or failed."""
        return self.stop_at_frames is not None and (self.reached_target or bool(self.issues))

    def _on_frame(self, n: int) -> None:
        if self.stop_at_frames is not None:
            if self.stopped:
                return
            if n != self.expected_next:
                self.issues.append(f"prefix_frame_order:got={n},expected={self.expected_next}")
                return
            self.frames_seen.append(n)
            self.unique_frames.add(n)
            self.expected_next += 1
            if self.expected_next >= self.stop_at_frames:
                self.reached_target = True
            return
        self.frames_seen.append(n)
        if n == self.expected_next:
            self.unique_frames.add(n)
            self.expected_next += 1
        elif n > self.expected_next:
            self.missing_frames += n - self.expected_next
            self.unique_frames.add(n)
            self.expected_next = n + 1
        elif n == self.expected_next - 1:
            self.duplicate_frames += 1
        else:
            self.out_of_order_frames += 1

    def feed(self, raw_bytes: bytes, *, ts_us: int = 0) -> bool:
        """Feed raw SSE bytes via ``SSEParser``; return True once stopped in prefix mode."""
        if self.stopped:
            return True
        self.wire_bytes += len(raw_bytes)
        for msg in self._parser.feed(raw_bytes):
            if self.stopped:
                break
            if not msg.data:
                continue
            self._handle_event(self.wire_sse_events, ts_us, msg.event or "", msg.data)
            self.wire_sse_events += 1
        return self.stopped

    def finish(self) -> None:
        """Fail closed on any truncated UTF-8 sequence or unterminated trailing SSE frame."""
        if self._parser.has_incomplete_utf8:
            self.issues.append("truncated_utf8_eof")
        if self._parser.unfinished.strip():
            self.issues.append("unterminated_sse_frame")

    def _consume_text(self, text: str, ts_us: int, ev_idx: int) -> None:
        self.full_text_parts.append(text)
        before = len(self.frames_seen)
        self.pending_text = _consume_numbered_markers(
            self.pending_text + text, on_frame=self._on_frame
        )
        if self.first_valid_text_us is None and (
            len(self.frames_seen) > before or (self.expected_frames is None and text.strip())
        ):
            self.first_valid_text_us = ts_us
            self.first_valid_text_event_idx = ev_idx

    def _consume_reasoning(self, text: str, ts_us: int, ev_idx: int) -> None:
        if self.first_reasoning_us is None:
            self.first_reasoning_us = ts_us
            self.first_reasoning_event_idx = ev_idx
        self.last_reasoning_event_idx = ev_idx
        if self.first_valid_text_event_idx is not None:
            self.issues.append(f"reasoning_after_text:{ev_idx}")
        for m in _REASONING_MARKER_RE.finditer(text):
            self.reasoning_markers.append(int(m.group(1)))

    def _handle_event(self, ev_idx: int, ts_us: int, ev_name: str, data: str) -> None:
        trimmed = data.strip()
        prefix_mode = self.stop_at_frames is not None
        if self.saw_terminal:
            if trimmed:
                self.trailing_after_stop = True
            return
        if self.protocol == "chat" and trimmed == "[DONE]":
            self.saw_terminal = True
            if prefix_mode and not self.reached_target:
                self.issues.append(f"premature_done:frames={self.expected_next}")
            return
        try:
            obj = json.loads(trimmed)
        except json.JSONDecodeError:
            self.issues.append(f"invalid_json_event:{ev_idx}")
            return
        if not isinstance(obj, dict):
            self.issues.append(f"non_object_event:{ev_idx}")
            return
        if self.protocol == "messages" and ev_name:
            raw_type = obj.get("type")
            if not isinstance(raw_type, str) or raw_type != ev_name:
                self.issues.append(f"event_type_mismatch:{ev_name}!={raw_type}:{ev_idx}")
                return
        is_err_frame = obj.get("error") is not None or (
            self.protocol == "messages" and obj.get("type") == "error"
        )
        if is_err_frame:
            if prefix_mode:
                self.issues.append(f"prefix_error_event:{ev_idx}")
            elif _is_valid_error_payload(self.protocol, obj):
                self.issues.append(f"stream_error_event:{ev_idx}")
            else:
                self.issues.append(f"malformed_error_event:{ev_idx}")
            return
        if self.protocol == "chat":
            self._handle_chat(ev_idx, ts_us, obj, prefix_mode=prefix_mode)
        else:
            self._handle_messages(ev_idx, ts_us, obj, prefix_mode=prefix_mode)

    def _handle_chat(
        self, ev_idx: int, ts_us: int, obj: dict[str, Any], *, prefix_mode: bool
    ) -> None:
        usage = obj.get("usage")
        if isinstance(usage, dict) and usage:
            self.saw_usage = True
            if isinstance(usage.get("prompt_tokens"), int):
                self.usage_prompt = int(usage["prompt_tokens"])
            if isinstance(usage.get("completion_tokens"), int):
                self.usage_completion = int(usage["completion_tokens"])
        choices = obj.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return
        choice = choices[0]
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
        content = delta.get("content")
        reasoning = (
            delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
        )
        tcs = delta.get("tool_calls")
        has_text = isinstance(content, str) and bool(content)
        has_reas = isinstance(reasoning, str) and bool(reasoning)
        has_tools = isinstance(tcs, list) and bool(tcs)
        if self.saw_stop_reason and (has_text or has_reas or has_tools):
            self.issues.append("content_after_finish_reason")
            if prefix_mode:
                return
        if not (has_text or has_reas or has_tools) and delta.get("role"):
            self.role_only_events += 1
        if has_reas:
            self._consume_reasoning(reasoning, ts_us, ev_idx)
        if has_text:
            self._consume_text(content, ts_us, ev_idx)
            if self.stopped:
                return
        if has_tools:
            for tc in tcs:
                raw_idx = tc.get("index", 0) if isinstance(tc, dict) else None
                if (
                    not isinstance(tc, dict)
                    or isinstance(raw_idx, bool)
                    or not isinstance(raw_idx, int)
                    or raw_idx < 0
                ):
                    self.issues.append(f"malformed_tool_delta:{ev_idx}")
                    continue
                t_idx = raw_idx
                st = self.tool_state.setdefault(
                    t_idx, {"index": t_idx, "id": "", "name": "", "raw_args": []}
                )
                if isinstance(tc.get("id"), str) and tc["id"] and not st["id"]:
                    st["id"] = tc["id"]
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                if isinstance(fn.get("name"), str) and fn["name"] and not st["name"]:
                    st["name"] = fn["name"]
                arg_part = fn.get("arguments")
                if isinstance(arg_part, dict):
                    arg_part = json.dumps(arg_part)
                if isinstance(arg_part, str) and arg_part:
                    if self.first_tool_delta_us is None:
                        self.first_tool_delta_us = ts_us
                    st["raw_args"].append(arg_part)
        fr = choice.get("finish_reason")
        if isinstance(fr, str) and fr:
            if self.saw_stop_reason:
                self.issues.append(f"duplicate_finish_reason:{fr}")
            else:
                self.saw_stop_reason = True
                self.stop_reason = fr
            if prefix_mode and not self.reached_target:
                self.issues.append(f"premature_finish_reason:{fr}:frames={self.expected_next}")

    def _handle_messages(
        self, ev_idx: int, ts_us: int, obj: dict[str, Any], *, prefix_mode: bool
    ) -> None:
        raw_type = obj.get("type")
        ev_type = raw_type if isinstance(raw_type, str) else ""
        if ev_type == "ping":
            return
        if ev_type == "message_start":
            if self.saw_message_start:
                self.issues.append("duplicate_message_start")
            self.saw_message_start = True
            u = (
                ((obj.get("message") or {}).get("usage"))
                if isinstance(obj.get("message"), dict)
                else {}
            )
            if isinstance(u, dict) and isinstance(u.get("input_tokens"), int):
                self.start_input_seed = int(u["input_tokens"])
            return
        if not self.saw_message_start:
            self.issues.append(f"event_before_message_start:{ev_type}")
            return
        if ev_type == "content_block_start":
            b_idx = obj.get("index")
            cb = obj.get("content_block") if isinstance(obj.get("content_block"), dict) else {}
            b_type = str(cb.get("type") or "")
            if self.saw_message_delta:
                self.issues.append("event_after_message_delta:content_block_start")
            if (
                self.open_block is not None
                or isinstance(b_idx, bool)
                or not isinstance(b_idx, int)
                or b_idx != self.next_block_idx
                or not b_type
            ):
                self.issues.append("invalid_content_block_start")
                return
            self.open_block = (b_idx, b_type)
            self.next_block_idx = b_idx + 1
            self.block_order.append(b_type)
            if b_type == "tool_use":
                self.tool_state[b_idx] = {
                    "index": b_idx,
                    "id": str(cb.get("id") or ""),
                    "name": str(cb.get("name") or ""),
                    "raw_args": [],
                }
            return
        if ev_type == "content_block_delta":
            b_idx = obj.get("index")
            if self.saw_message_delta:
                self.issues.append("event_after_message_delta:content_block_delta")
            if (
                self.open_block is None
                or isinstance(b_idx, bool)
                or not isinstance(b_idx, int)
                or b_idx != self.open_block[0]
            ):
                self.issues.append("delta_for_closed_or_wrong_block")
                return
            b_type = self.open_block[1]
            delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
            d_type = str(delta.get("type") or "")
            if d_type == "text_delta":
                if b_type != "text":
                    self.issues.append(f"text_delta_in_{b_type}_block")
                    return
                text = delta.get("text")
                if isinstance(text, str) and text:
                    self._consume_text(text, ts_us, ev_idx)
            elif d_type in ("thinking_delta", "signature_delta"):
                if b_type != "thinking":
                    self.issues.append(f"thinking_delta_in_{b_type}_block")
                elif (
                    d_type == "thinking_delta"
                    and isinstance(delta.get("thinking"), str)
                    and delta["thinking"]
                ):
                    self._consume_reasoning(delta["thinking"], ts_us, ev_idx)
            elif d_type == "input_json_delta":
                if b_type != "tool_use":
                    self.issues.append(f"input_json_delta_in_{b_type}_block")
                elif isinstance(delta.get("partial_json"), str) and delta["partial_json"]:
                    if self.first_tool_delta_us is None:
                        self.first_tool_delta_us = ts_us
                    self.tool_state[int(b_idx)]["raw_args"].append(delta["partial_json"])
            elif prefix_mode:
                self.issues.append(f"prefix_unknown_delta_type:{d_type}")
            return
        if ev_type == "content_block_stop":
            b_idx = obj.get("index")
            if self.saw_message_delta:
                self.issues.append("event_after_message_delta:content_block_stop")
            if (
                self.open_block is None
                or isinstance(b_idx, bool)
                or not isinstance(b_idx, int)
                or b_idx != self.open_block[0]
            ):
                self.issues.append("block_stop_mismatch")
            else:
                self.open_block = None
            return
        if ev_type == "message_delta":
            if self.saw_message_delta or self.open_block is not None:
                self.issues.append("invalid_message_delta")
            self.saw_message_delta = True
            delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
            if isinstance(delta.get("stop_reason"), str) and delta["stop_reason"]:
                self.saw_stop_reason = True
                self.stop_reason = delta["stop_reason"]
            u = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            if u:
                self.saw_usage = True
                if isinstance(u.get("input_tokens"), int):
                    self.usage_prompt = int(u["input_tokens"])
                if isinstance(u.get("output_tokens"), int):
                    self.usage_completion = int(u["output_tokens"])
            if prefix_mode and not self.reached_target:
                self.issues.append(f"premature_message_delta:frames={self.expected_next}")
            return
        if ev_type == "message_stop":
            if self.open_block is not None or not self.saw_message_delta:
                self.issues.append("invalid_message_stop")
            self.saw_terminal = True
            if prefix_mode and not self.reached_target:
                self.issues.append(f"premature_message_stop:frames={self.expected_next}")


class StreamingPrefixTracker(SSEStreamChecker):
    """Incremental disconnect-prefix tracker reusing ``SSEStreamChecker`` + ``SSEParser``."""

    def __init__(self, protocol: str, *, target_frames: int) -> None:
        super().__init__(protocol, stop_at_frames=int(target_frames))
        self.target_frames = int(target_frames)

    @property
    def errors(self) -> list[str]:
        """Return validation issues recorded while tracking the stream prefix."""
        return self.issues


def validate_sse_stream(
    protocol: str,
    chunks: Sequence[bytes | tuple[int, bytes]],
    *,
    expected_frames: int | None = None,
    expected_prompt_tokens: int | None = 16,
    expected_completion_tokens: int | None = None,
    expected_stop_reason: str | None = "__default__",
    expect_tool_calls: bool = False,
    expected_tool_count: int | None = None,
    expected_tool_name: str | None = None,
    expected_reasoning_frames: int = 0,
    require_usage: bool = True,
) -> dict[str, Any]:
    """Validate a known-Mock Chat or Messages SSE stream using ``SSEParser``."""
    proto = validate_protocol_name(protocol)
    if expected_stop_reason == "__default__":
        expected_stop_reason = "stop" if proto == "chat" else "end_turn"
    chk = SSEStreamChecker(proto, expected_frames=expected_frames)
    for idx, item in enumerate(chunks):
        ts_us, raw = (int(item[0]), item[1]) if isinstance(item, tuple) else (idx * 1000, item)
        chk.feed(raw, ts_us=ts_us)
    chk.finish()

    issues = chk.issues
    tool_calls_out: list[dict[str, Any]] = []
    for t_idx in sorted(chk.tool_state):
        st = chk.tool_state[t_idx]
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
        if not st["id"] or not st["name"]:
            issues.append(f"missing_tool_identity:index={t_idx}")
        if expected_tool_name and st["name"] != expected_tool_name:
            issues.append(f"tool_name_mismatch:expected={expected_tool_name},got={st['name']}")

    if proto == "chat":
        if not chk.saw_terminal:
            issues.append("missing_done_marker")
        if chk.trailing_after_stop:
            issues.append("trailing_data_after_done")
    else:
        if not chk.saw_message_start:
            issues.append("missing_message_start")
        if chk.open_block is not None:
            issues.append(f"unclosed_content_block:{chk.open_block[0]}")
        if not chk.saw_message_delta:
            issues.append("missing_message_delta")
        if not chk.saw_terminal:
            issues.append("missing_message_stop")
        if chk.trailing_after_stop:
            issues.append("trailing_data_after_message_stop")

    if chk.pending_text:
        issues.append(f"dangling_marker_fragment:{chk.pending_text!r}")
    if chk.missing_frames:
        issues.append(f"missing_frames:{chk.missing_frames}")
    if chk.duplicate_frames:
        issues.append(f"duplicate_frames:{chk.duplicate_frames}")
    if chk.out_of_order_frames:
        issues.append(f"out_of_order_frames:{chk.out_of_order_frames}")
    full_text = "".join(chk.full_text_parts)
    logical_frames = len(chk.unique_frames)
    if expected_frames is not None and (
        logical_frames != expected_frames or chk.expected_next != expected_frames
    ):
        issues.append(
            f"frame_count_mismatch:seen={logical_frames},next={chk.expected_next},expected={expected_frames}"
        )
    if expected_frames == 0 and full_text:
        issues.append("unexpected_text_content")
    if expect_tool_calls and (
        not tool_calls_out
        or (expected_tool_count is not None and len(tool_calls_out) != expected_tool_count)
    ):
        issues.append(f"tool_call_count_mismatch:got={len(tool_calls_out)}")
    if expected_reasoning_frames > 0:
        if chk.reasoning_markers != list(range(expected_reasoning_frames)):
            issues.append(f"reasoning_mismatch:seen={len(chk.reasoning_markers)}")
        if proto == "messages" and "thinking" not in chk.block_order:
            issues.append("missing_thinking_block")
        if (
            chk.first_valid_text_event_idx is not None
            and chk.last_reasoning_event_idx is not None
            and chk.last_reasoning_event_idx >= chk.first_valid_text_event_idx
            and not any(x.startswith("reasoning_after_text:") for x in issues)
        ):
            issues.append("reasoning_not_before_text")
    if expected_stop_reason is not None and chk.stop_reason != expected_stop_reason:
        issues.append(f"stop_reason_mismatch:expected={expected_stop_reason},got={chk.stop_reason}")

    eff_prompt = (
        chk.usage_prompt
        if proto == "chat" or chk.usage_prompt is not None
        else chk.start_input_seed
    )
    if require_usage:
        if not chk.saw_usage:
            issues.append("missing_usage")
        else:
            if expected_prompt_tokens is not None and eff_prompt != expected_prompt_tokens:
                issues.append(
                    f"prompt_tokens_mismatch:expected={expected_prompt_tokens},got={eff_prompt}"
                )
            if (
                expected_completion_tokens is not None
                and chk.usage_completion != expected_completion_tokens
            ):
                issues.append(
                    f"completion_tokens_mismatch:expected={expected_completion_tokens},got={chk.usage_completion}"
                )

    out: dict[str, Any] = {
        "protocol": proto,
        "ok": not issues,
        "issues": issues,
        "wire_sse_events": chk.wire_sse_events,
        "wire_bytes": chk.wire_bytes,
        "logical_content_frames": logical_frames,
        "raw_markers_seen": len(chk.frames_seen),
        "frames_seen": chk.frames_seen,
        "duplicate_frames": chk.duplicate_frames,
        "out_of_order_frames": chk.out_of_order_frames,
        "first_valid_text_us": chk.first_valid_text_us,
        "first_valid_text_event_idx": chk.first_valid_text_event_idx,
        "first_reasoning_us": chk.first_reasoning_us,
        "first_reasoning_event_idx": chk.first_reasoning_event_idx,
        "last_reasoning_event_idx": chk.last_reasoning_event_idx,
        "reasoning_frames": len(chk.reasoning_markers),
        "first_tool_delta_us": chk.first_tool_delta_us,
        "tool_calls": tool_calls_out,
        "full_text": full_text,
        "saw_usage": chk.saw_usage,
        "usage": {
            "prompt_tokens": eff_prompt,
            "completion_tokens": chk.usage_completion,
            **(
                {"input_tokens": eff_prompt, "output_tokens": chk.usage_completion}
                if proto == "messages"
                else {}
            ),
        },
    }
    if proto == "chat":
        out.update(
            {
                "role_only_events": chk.role_only_events,
                "finish_reason": chk.stop_reason,
                "saw_done": chk.saw_terminal,
            }
        )
    else:
        out.update(
            {
                "block_order": chk.block_order,
                "stop_reason": chk.stop_reason,
                "saw_message_stop": chk.saw_terminal,
            }
        )
    return out


def validate_json_response(
    protocol: str,
    payload: Mapping[str, Any],
    *,
    expected_text: str | None = "[000000]",
    expected_prompt_tokens: int | None = 16,
    expected_completion_tokens: int | None = 1,
    expected_stop_reason: str | None = "__default__",
) -> dict[str, Any]:
    """Validate a known-Mock non-streaming Chat or Messages JSON response."""
    proto = validate_protocol_name(protocol)
    if expected_stop_reason == "__default__":
        expected_stop_reason = "stop" if proto == "chat" else "end_turn"
    issues: list[str] = []
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}

    if proto == "chat":
        choices = payload.get("choices")
        choice = (
            choices[0]
            if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict)
            else None
        )
        if choice is None:
            issues.append("invalid_choices")
            choice = {}
        msg = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        if msg.get("tool_calls"):
            issues.append("unexpected_tool_calls")
        full_text = msg.get("content") if isinstance(msg.get("content"), str) else ""
        stop_val = choice.get("finish_reason")
        p_tok, c_tok = usage.get("prompt_tokens"), usage.get("completion_tokens")
    else:
        if payload.get("type") != "message" or payload.get("role") != "assistant":
            issues.append("invalid_messages_envelope")
        stop_val = payload.get("stop_reason")
        blocks = payload.get("content")
        if not isinstance(blocks, list):
            issues.append("missing_content_blocks")
            blocks = []
        if any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks):
            issues.append("unexpected_tool_use")
        full_text = "".join(
            b["text"]
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
        p_tok, c_tok = usage.get("input_tokens"), usage.get("output_tokens")

    if expected_stop_reason is not None and stop_val != expected_stop_reason:
        issues.append(f"stop_reason_mismatch:expected={expected_stop_reason},got={stop_val}")
    if expected_text is not None and full_text != expected_text:
        issues.append(f"content_mismatch:expected={expected_text!r},got={full_text!r}")
    if expected_prompt_tokens is not None and p_tok != expected_prompt_tokens:
        issues.append(f"prompt_tokens_mismatch:expected={expected_prompt_tokens},got={p_tok}")
    if expected_completion_tokens is not None and c_tok != expected_completion_tokens:
        issues.append(
            f"completion_tokens_mismatch:expected={expected_completion_tokens},got={c_tok}"
        )

    return {
        "protocol": proto,
        "ok": not issues,
        "issues": issues,
        "full_text": full_text,
        ("finish_reason" if proto == "chat" else "stop_reason"): stop_val,
        "usage": {
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            **({"input_tokens": p_tok, "output_tokens": c_tok} if proto == "messages" else {}),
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
    """Summarize smoke observations across input profiles (1 KiB vs 100 KiB vs 300 KiB).

    Each cell records its explicit ``sample_count`` and scope boundary: single-sample
    smoke runs verify wire bytes, token estimates, and logging flags, and must not be
    interpreted as statistical overhead benchmarks.
    """
    by_proto: dict[str, dict[str, list[Mapping[str, Any]]]] = {}
    for item in entries:
        proto = str(item.get("protocol", "chat"))
        prof = str(item.get("input_profile", "custom"))
        by_proto.setdefault(proto, {}).setdefault(prof, []).append(item)

    comparisons: list[dict[str, Any]] = []
    sample_counts: dict[str, int] = {}
    for proto, prof_map in sorted(by_proto.items()):
        base_list = prof_map.get("short_en_1k") or []
        base = base_list[-1] if base_list else None
        for prof in ("short_en_1k", "zh_multi_turn_100k", "long_tools_300k"):
            cur_list = prof_map.get(prof) or []
            if not cur_list:
                continue
            cur = cur_list[-1]
            sample_counts[f"{proto}:{prof}"] = len(cur_list)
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
                    "sample_count": len(cur_list),
                    "content_utf8_bytes": cur.get("content_utf8_bytes"),
                    "serialized_request_bytes": cur.get("serialized_request_bytes"),
                    "estimated_tokens": cur.get("estimated_tokens"),
                    "latency_ms": lat_ms,
                    "vs_short_en_1k_delta_ms": delta_ms,
                    "vs_short_en_1k_ratio": ratio,
                    "store_full_content": cur.get("store_full_content", False),
                }
            )
    return {
        "scope": "smoke_sample_not_overhead_benchmark",
        "total_samples": len(entries),
        "sample_count_per_cell": sample_counts,
        "note": (
            "Smoke sample summary only (typically 1 request per protocol/profile); "
            "verifies byte/token accounting and logging flags, not statistical overhead."
        ),
        "profiles": comparisons,
    }
