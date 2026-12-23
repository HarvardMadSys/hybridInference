"""Minimal provider profiles for OpenAICompatAdapter usage extraction.

Profiles define how to normalize upstream usage data into the public UsageInfo
format. Names are chosen to grow into a fuller framework later.
"""

from __future__ import annotations

import math
import re
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING, Any

from serving.config.app_config import config_value
from serving.utils.logging import get_logger
from serving.utils.token_utils import (
    extract_cache_tokens,
    extract_reasoning_tokens,
    optional_token_count,
)

from .base import UsageInfo, converts_client_body

if TYPE_CHECKING:
    from collections.abc import Callable

logger = get_logger(__name__)


class ProviderProfile(str, Enum):  # noqa: UP042 -- StrEnum changes str()/format(); convert after review
    """Provider profile identifier for usage extraction strategy."""

    DEFAULT = "default"
    DEEPSEEK = "deepseek"
    KIMI = "kimi"
    MINIMAX = "minimax"
    OPENROUTER = "openrouter"
    ZAI = "zai"


def get_usage_normalizer(
    profile: ProviderProfile,
    *,
    null_cache_details_means_miss: bool = False,
) -> Callable[[dict[str, Any]], UsageInfo]:
    """Return the usage normalizer for the given profile.

    ``null_cache_details_means_miss`` is the route's own statement that a null
    ``*_tokens_details`` block from this endpoint is a reported cache miss
    rather than silence; see ``ModelConfig.null_cache_details_means_miss``.
    Every profile reaches the shared extractors, so every profile honors it.
    """
    base: Callable[..., UsageInfo]
    if profile == ProviderProfile.DEEPSEEK:
        base = normalize_usage_deepseek
    elif profile == ProviderProfile.OPENROUTER:
        base = normalize_usage_openrouter
    else:
        base = normalize_usage_default
    if not null_cache_details_means_miss:
        return base
    return partial(base, null_cache_details_means_miss=True)


def filter_response_format(
    profile: ProviderProfile, response_format: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Return the response_format dict to forward upstream, or None to omit.

    Profile-specific filtering preserves compatibility with providers that
    support only a subset of structured-output options.
    """
    if not response_format:
        return None
    if profile == ProviderProfile.DEEPSEEK:
        if response_format.get("type") == "json_object":
            return {"type": "json_object"}
        return None
    return response_format


def filter_sampling_params(
    profile: ProviderProfile, validated_params: dict[str, Any]
) -> dict[str, Any]:
    """Drop sampling params the provider rejects outside a fixed value.

    Moonshot's Kimi coding-plan endpoint 400s any ``top_p`` other than its
    hardcoded 0.95 ("invalid top_p: only 0.95 is allowed for this model"),
    which real client defaults (e.g. Claude Code's ``top_p: 1``) routinely
    violate. Rather than clamp to a value the client didn't ask for, drop the
    field so Kimi applies its own compliant default.
    """
    if profile != ProviderProfile.KIMI or "top_p" not in validated_params:
        return validated_params
    return {k: v for k, v in validated_params.items() if k != "top_p"}


def supports_guided_json(profile: ProviderProfile) -> bool:
    """Whether the provider supports the vLLM-style guided_json extension."""
    # Kimi (Moonshot) is a proprietary API: it speaks OpenAI-style
    # response_format (incl. json_schema) but not the vLLM guided_json field.
    return profile not in (ProviderProfile.DEEPSEEK, ProviderProfile.KIMI)


def default_chat_path(profile: ProviderProfile) -> str | None:
    """Return the provider's non-standard chat path, if any."""
    if profile == ProviderProfile.ZAI:
        return "/chat/completions"
    return None


@converts_client_body
def normalize_tools_for_profile(
    profile: ProviderProfile, tools: list[dict[str, Any]] | None
) -> list[dict[str, Any]] | None:
    """Return provider-specific normalized tool definitions."""
    if not tools:
        return tools
    if profile == ProviderProfile.KIMI:
        return [_sanitize_kimi_tool_schema(tool) for tool in tools]
    if profile == ProviderProfile.MINIMAX:
        return [_ensure_minimax_parameters(tool) for tool in tools]
    return tools


def _sanitize_kimi_tool_schema(tool: dict[str, Any]) -> dict[str, Any]:
    """Drop a redundant parent "type" declared beside "anyOf" for Moonshot.

    Moonshot's JSON Schema validator rejects a schema node that declares both
    "type" and a sibling "anyOf" ("type should be defined in anyOf items
    instead of the parent schema"), even when every anyOf branch already
    declares its own "type" -- as discriminated-union tool schemas (e.g.
    Claude Code's own agent/task tools) commonly do.
    """
    function = tool.get("function")
    if not isinstance(function, dict) or "parameters" not in function:
        return tool
    return {
        **tool,
        "function": {
            **function,
            "parameters": _strip_type_beside_anyof(function["parameters"]),
        },
    }


def _strip_type_beside_anyof(schema: Any) -> Any:
    """Recursively remove a parent "type" that sits next to "anyOf".

    Rather than deleting the parent ``type`` outright (which would loosen the
    schema when a branch relies on the parent for its only type constraint --
    object-only keywords like ``required``/``properties`` don't reject
    non-objects), push it down into any ``anyOf`` branch that doesn't already
    declare its own ``type``, then drop it from the parent. This preserves the
    original validation semantics while satisfying Moonshot's rule that ``type``
    live in the ``anyOf`` items instead of beside them. The push-down runs
    before recursion so a branch that gains a ``type`` next to its own nested
    ``anyOf`` is normalized on the way down.
    """
    if isinstance(schema, dict):
        node = dict(schema)
        if "anyOf" in node and "type" in node and isinstance(node["anyOf"], list):
            parent_type = node["type"]
            node["anyOf"] = [
                {"type": parent_type, **branch}
                if isinstance(branch, dict) and "type" not in branch
                else branch
                for branch in node["anyOf"]
            ]
            del node["type"]
        return {key: _strip_type_beside_anyof(value) for key, value in node.items()}
    if isinstance(schema, list):
        return [_strip_type_beside_anyof(item) for item in schema]
    return schema


def _ensure_minimax_parameters(tool: dict[str, Any]) -> dict[str, Any]:
    """Default a missing/empty "parameters" schema for MiniMax.

    MiniMax rejects tool definitions with no parameters schema at all
    ("invalid params, function name or parameters is empty"), even though
    omitting "parameters" for a no-argument tool is valid per the OpenAI spec
    that other providers accept as-is.
    """
    function = tool.get("function")
    if not isinstance(function, dict) or function.get("parameters"):
        return tool
    return {
        **tool,
        "function": {**function, "parameters": {"type": "object", "properties": {}}},
    }


@converts_client_body
def normalize_messages_for_profile(
    profile: ProviderProfile, messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return provider-specific normalized request messages.

    MiniMax strictly requires that every assistant message carrying
    ``tool_calls`` be immediately followed by ``tool`` messages answering all
    of its ids, and that every ``tool`` message answer the immediately
    preceding assistant's ``tool_calls``; anything else is rejected with
    "invalid params, tool call result does not follow tool call (2013)".
    Real agent-client histories routinely violate this (results delivered many
    turns later, or re-sent without their originating call) and every other
    provider accepts them, so for the MINIMAX profile the gateway sanitizes
    the history instead of letting the upstream 400. All other profiles pass
    through unchanged.
    """
    if profile != ProviderProfile.MINIMAX or not messages:
        return messages
    return _enforce_minimax_tool_adjacency(messages)


# Cohere's own models by upstream name: ``CohereLabs/c4ai-command-a-03-2025``,
# ``cohere/command-a``, ``command-r-plus``. Matched at the start of the name or
# of a path segment, so a provider suffix (``DeepSeek-V4-Flash:cohere``) is not
# one: another vendor's model that Cohere serves takes an empty turn.
_COHERE_MODEL_RE = re.compile(
    r"(?:^|/)(?:cohere(?:labs|forai)?[/._-]|c4ai-|command-(?:a|r7b|r|light|nightly)(?:[-:.]|$))",
    re.IGNORECASE,
)


def drop_reasoning_only_turns(
    upstream_model: str, messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Drop assistant turns holding only reasoning, for Cohere's own models.

    A reply cut off while thinking comes back as an assistant message with
    empty content and ``reasoning_content``. Cohere was reported to refuse it
    ("must have non-empty content or tool calls", #2137), and the client sends
    it again with every later turn. Other upstreams read it, so this goes by
    the model asked for, not by the profile, which names the provider.

    Copy-on-write: the input list and its messages are never mutated.
    """
    if not _COHERE_MODEL_RE.search(upstream_model):
        return messages
    return [
        msg
        for msg in messages
        if not (
            msg.get("role") == "assistant"
            and msg.get("reasoning_content")
            and not msg.get("content")
            and not msg.get("tool_calls")
        )
    ]


def _enforce_minimax_tool_adjacency(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop orphan tool_calls and downgrade orphan tool results for MiniMax.

    Copy-on-write: the input list and its message dicts are never mutated.

    - An assistant ``tool_calls`` entry survives only if a ``tool`` message in
      the contiguous run immediately following that assistant answers its id.
      If some entries are orphaned the list is filtered; if none survive the
      ``tool_calls`` key is removed, and an assistant message left without
      content or ``reasoning_content`` is dropped entirely.
    - A ``tool`` message survives only if its governing assistant (the nearest
      preceding non-tool message) kept a matching tool_call id; otherwise it
      is downgraded to a plain user message carrying the same content.
    """
    # Pass 1: for each assistant tool_calls message, keep only the ids
    # answered by the contiguous run of tool messages right after it.
    kept_ids_by_index: dict[int, set[Any]] = {}
    for i, msg in enumerate(messages):
        if msg.get("role") != "assistant":
            continue
        tool_calls = msg.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            continue
        answered: set[Any] = set()
        j = i + 1
        while j < len(messages) and messages[j].get("role") == "tool":
            answered.add(messages[j].get("tool_call_id"))
            j += 1
        kept_ids_by_index[i] = {
            call.get("id")
            for call in tool_calls
            if isinstance(call, dict) and call.get("id") in answered
        }

    # Pass 2: rebuild the history with orphans filtered or downgraded.
    normalized: list[dict[str, Any]] = []
    for i, msg in enumerate(messages):
        if i in kept_ids_by_index:
            kept_ids = kept_ids_by_index[i]
            tool_calls = msg["tool_calls"]
            kept = [
                call for call in tool_calls if isinstance(call, dict) and call.get("id") in kept_ids
            ]
            if len(kept) == len(tool_calls):
                normalized.append(msg)
            elif kept:
                normalized.append({**msg, "tool_calls": kept})
            else:
                stripped = {k: v for k, v in msg.items() if k != "tool_calls"}
                content = stripped.get("content")
                if (content is None or content == "") and not stripped.get("reasoning_content"):
                    continue  # tool_calls-only turn: nothing left worth sending
                if content is None:
                    # The turn's reasoning (#2137) is still worth sending; an
                    # assistant message without tool_calls needs a content.
                    stripped["content"] = ""
                normalized.append(stripped)
        elif msg.get("role") == "tool":
            governing = i - 1
            while governing >= 0 and messages[governing].get("role") == "tool":
                governing -= 1
            if governing >= 0 and msg.get("tool_call_id") in kept_ids_by_index.get(governing, ()):
                normalized.append(msg)
            else:
                content = msg.get("content")
                normalized.append({"role": "user", "content": "" if content is None else content})
        else:
            normalized.append(msg)
    return normalized


def resolve_tool_choice_for_profile(profile: ProviderProfile, tool_choice: Any) -> Any:
    """Resolve provider-specific tool choice defaults."""
    if tool_choice is not None:
        return tool_choice
    return None


# Seconds an upstream may go silent *mid-stream* -- between two data-bearing SSE
# frames -- before the gateway declares it stalled. On by default: a detector
# that has to be switched on per deployment is a detector that is off everywhere
# it is needed.
#
# Why 180s. Measured single-stream on an H200 SGLang replica (TP=2,
# DeepSeek-V4-Flash, `/flush_cache` before every point), inter-token latency is
# 2.25-3.98 ms at 3.1-4.7 tokens per SSE chunk across 4K-1M input -- so a healthy
# stream's frame-to-frame gap is single-digit milliseconds, and ~100 ms per
# stream even at c=128 saturation. 180s is three orders of magnitude above that.
# The headroom is not for decode, it is for the one legitimate mid-stream stall
# this backend can produce: a request retracted when the KV pool fills has to be
# re-prefilled from scratch, and the worst prefill measured on this hardware (a
# full 1M-token prompt) is 138s. 180s clears that with ~30% to spare.
#
# The ceiling is the deployment proxy's own byte-anchored 300s read timeout:
# once that fires, every in-flight stream on the replica dies at once and the
# gateway learns about the stall only as a bare EOF. Sitting 120s below it means
# the gateway reaches its own verdict first, marks the endpoint unhealthy, and
# stops committing new streams to a replica that is already dead.
_DEFAULT_STREAM_IDLE_TIMEOUT_S = 180.0


def _positive_timeout_env(name: str, default: float | None) -> float | None:
    """Parse a timeout setting: unset -> default, non-positive -> disabled."""
    raw = config_value(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; falling back to %r", name, raw, default)
        return default
    return value if value > 0 else None


def get_stream_idle_timeout_seconds(profile: ProviderProfile) -> float | None:
    """Return the mid-stream idle timeout in seconds.

    This is the *inter-chunk* budget and nothing else: it starts only once the
    upstream has delivered its first frame, so a slow first token (a long prefill
    on a 1M-context model) is never charged against it. The wait for that first
    frame is :func:`get_stream_first_byte_timeout_seconds`.

    ``STREAM_IDLE_TIMEOUT_SECONDS`` overrides the default; a non-positive value
    disables the detector entirely.
    """
    del profile
    return _positive_timeout_env("STREAM_IDLE_TIMEOUT_SECONDS", _DEFAULT_STREAM_IDLE_TIMEOUT_S)


def get_stream_first_byte_timeout_seconds(profile: ProviderProfile) -> float | None:
    """Return the connect-to-first-frame timeout in seconds, if configured.

    Unbounded by default, and deliberately so. This budget covers prefill, and
    prefill is legitimately slow: 138s for a full 1M-token prompt on the local
    sglang replicas, more when the request queues behind others. There is no
    value that separates "still prefilling" from "wedged during prefill" using
    only the information the gateway has, so the conservative choice is to bound
    the case we *can* tell apart (mid-stream silence) and leave this one to the
    deployment proxy and ``STREAM_REQUEST_TIMEOUT_SECONDS``.

    Set ``STREAM_FIRST_BYTE_TIMEOUT_SECONDS`` to opt a deployment in.
    """
    del profile
    return _positive_timeout_env("STREAM_FIRST_BYTE_TIMEOUT_SECONDS", None)


def extract_tool_calls_for_profile(
    profile: ProviderProfile, message: dict[str, Any]
) -> list[dict[str, Any]] | None:
    """Extract or normalize tool calls from a response message."""
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        return tool_calls
    return None


def normalize_usage_default(
    usage_data: dict[str, Any], *, null_cache_details_means_miss: bool = False
) -> UsageInfo:
    """Standard OpenAI-compatible usage extraction.

    Uses extract_reasoning_tokens and extract_cache_tokens to handle nested
    provider-specific formats such as:
    - completion_tokens_details.reasoning_tokens (ZAI, MiniMax, OpenAI o1)
    - prompt_tokens_details.cached_tokens (ZAI, MiniMax, Chutes, OpenAI)
    in addition to top-level fields.

    ``null_cache_details_means_miss`` comes from the route config and licenses
    reading a null details block as a reported 0.
    """
    cache_read, cache_write = extract_cache_tokens(
        usage_data, null_details_means_miss=null_cache_details_means_miss
    )
    reasoning = optional_token_count(extract_reasoning_tokens(usage_data))

    return UsageInfo(
        prompt_tokens=usage_data.get("prompt_tokens", 0),
        completion_tokens=usage_data.get("completion_tokens", 0),
        total_tokens=usage_data.get("total_tokens", 0),
        reasoning_tokens=reasoning or 0,
        cache_read_tokens=cache_read or 0,
        cache_write_tokens=cache_write or 0,
        cache_read_reported=cache_read is not None,
        reasoning_reported=reasoning is not None,
    )


def normalize_usage_deepseek(
    usage_data: dict[str, Any], *, null_cache_details_means_miss: bool = False
) -> UsageInfo:
    """Extract DeepSeek usage: the shared extractors plus DeepSeek's own fields.

    The DeepSeek API returns prompt_cache_hit_tokens (cache reads) and
    prompt_cache_miss_tokens (uncached) alongside prompt_tokens. Per their API,
    prompt_tokens already includes the cached portion (OpenAI semantic), so it
    is kept as-is and cache_read_tokens is surfaced for separate rate
    application in calculate_cost.

    The profile is chosen by the route's ``kind``, which names the model's
    vendor as readily as the server answering, so a ``kind: deepseek`` route
    can sit in front of a self-hosted vLLM or SGLang engine that reports cache
    reads as prompt_tokens_details.cached_tokens. normalize_usage_default reads
    both spellings, so this builds on it and adds only what is DeepSeek's own:
    a miss count alone is a reported zero hit, and hit + miss stands in for an
    absent prompt_tokens.
    """
    info = normalize_usage_default(
        usage_data, null_cache_details_means_miss=null_cache_details_means_miss
    )

    if not info.cache_read_reported and usage_data.get("prompt_cache_miss_tokens") is not None:
        info.cache_read_tokens = 0
        info.cache_read_reported = True

    if not info.prompt_tokens:
        info.prompt_tokens = (usage_data.get("prompt_cache_hit_tokens", 0) or 0) + (
            usage_data.get("prompt_cache_miss_tokens", 0) or 0
        )

    return info


def normalize_usage_openrouter(
    usage_data: dict[str, Any], *, null_cache_details_means_miss: bool = False
) -> UsageInfo:
    """Extract usage info from an OpenRouter response (tokens + optional cost).

    OpenRouter reports `cost` (USD, per-request) when the request body sets
    `usage: {include: true}`. Cache and reasoning tokens (flat or nested under
    prompt_tokens_details / completion_tokens_details) are normalized by
    normalize_usage_default via the shared token_utils extractors.
    """
    base = normalize_usage_default(
        usage_data, null_cache_details_means_miss=null_cache_details_means_miss
    )

    cost = usage_data.get("cost")
    if cost is not None:
        try:
            parsed_cost = float(cost)
        except (TypeError, ValueError):
            logger.warning(
                "OpenRouter returned non-numeric cost %r (type=%s); upstream_cost_usd left null",
                cost,
                type(cost).__name__,
            )
        else:
            if not math.isfinite(parsed_cost):
                logger.warning("OpenRouter returned non-finite cost %r; ignoring", cost)
            elif parsed_cost < 0:
                logger.warning("OpenRouter returned negative cost %r; ignoring", cost)
            else:
                base.upstream_cost_usd = parsed_cost
    return base
