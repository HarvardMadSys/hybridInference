"""Claude (Anthropic) adapter for Google Vertex AI API.

This adapter interfaces with Claude models through Google Vertex
hybrid API which uses custom endpoints:
- Non-streaming: /v1:rawPredict
- Streaming: /v1:streamRawPredict

Key differences from standard Anthropic API:
- Uses 'api-key' header instead of 'x-api-key'
- Requires 'anthropic_version' parameter
- Different endpoint paths (Google Vertex AI style)

Format translation (OpenAI ↔ Claude Messages API) is shared with the
direct ``AnthropicAdapter`` via the ``claude_format`` module.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from contextlib import AbstractAsyncContextManager

from serving.stream import done_sentinel, make_final_usage_chunk, new_completion_id
from serving.utils.logging import get_logger
from serving.utils.tokens import dispatched_output_cap

from .base import BaseAdapter
from .claude_format import (
    ToolCallAccumulator,
    build_final_usage,
    convert_messages,
    convert_tool_choice,
    convert_tools,
    extract_system,
    handle_stream_event,
    is_output_event,
    map_stop_reason,
    parse_response_content,
    parse_usage,
)
from .dispatch_watch import report_first_token, report_hidden_reasoning
from .openai_compat import _key_pool_provider_label, completion_timeout_s
from .upstream_limiter import UpstreamSlot, acquire_upstream_slot, outcome_status, upstream_slot

logger = get_logger(__name__)


class ClaudeAdapter(BaseAdapter):
    """Adapter for Claude models via Google Vertex API."""

    # Anthropic API version
    ANTHROPIC_VERSION = "vertex-2023-10-16"

    async def _acquire_upstream_slot(self) -> UpstreamSlot:
        """Take an outbound concurrency slot for this endpoint's provider account.

        Single-key adapter, so the bucket — keyed on (provider label, key) — is
        fixed for the route. Raises ``UpstreamSaturated`` when the account's
        allowance is already full, which the router turns into a fallback to
        another endpoint. The streaming path holds the slot for the whole body
        iteration, not just the response open: concurrency means generations in
        flight.
        """
        return await acquire_upstream_slot(
            _key_pool_provider_label(self.config),
            self.config.api_key,
            base_url=self.config.base_url,
            deployment_type=self.config.deployment_type,
        )

    def _upstream_slot(self) -> AbstractAsyncContextManager[UpstreamSlot]:
        """Return an ``async with`` guard around :meth:`_acquire_upstream_slot`."""
        return upstream_slot(
            _key_pool_provider_label(self.config),
            self.config.api_key,
            base_url=self.config.base_url,
            deployment_type=self.config.deployment_type,
        )

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        """Execute a non-streaming chat completion request.

        Args:
            messages: Chat history in OpenAI-compatible format.
            **params: Parameters including system, max_tokens, temperature, etc.

        Returns:
            OpenAI-compatible response dictionary.
        """
        validated_params = self.validate_params(params)

        # Build Claude-specific payload
        # Note: API uses Vertex AI style - model is in URL, not payload
        payload: dict[str, Any] = {
            "anthropic_version": self.ANTHROPIC_VERSION,
            "messages": self._convert_messages(await self._inline_remote_media(messages)),
            # Claude Vertex expects message blocks; stream flag left to endpoint semantics
        }

        # Extract system prompt if present; otherwise derive from messages
        if params.get("system"):
            payload["system"] = params["system"]
        else:
            sys_text = self._extract_system(messages)
            if sys_text:
                payload["system"] = sys_text

        # Add validated parameters
        payload["max_tokens"] = validated_params.get("max_tokens", self.config.max_output_length)

        if "temperature" in validated_params:
            payload["temperature"] = validated_params["temperature"]

        if "top_p" in validated_params:
            payload["top_p"] = validated_params["top_p"]

        # top_k is never emitted by validate_params -- read the raw params
        # (same as openai_compat's supported-params passthrough).
        if "top_k" in params and "top_k" in self.config.supported_params:
            payload["top_k"] = params["top_k"]

        if "stop" in validated_params:
            # Claude calls these "stop_sequences"
            payload["stop_sequences"] = validated_params["stop"]

        # Tools support
        if params.get("tools") and self.config.supports_tools:
            converted_tools = self._convert_tools(params["tools"])
            if converted_tools:
                payload["tools"] = converted_tools

                if params.get("tool_choice") or params.get("parallel_tool_calls") is False:
                    convert_tool_choice(params.get("tool_choice"), payload)
                    if params.get("parallel_tool_calls") is False:
                        choice = payload.get("tool_choice")
                        if choice is None:
                            choice = {"type": "auto"}
                            payload["tool_choice"] = choice
                        if choice.get("type") in {"auto", "any", "tool"}:
                            choice["disable_parallel_tool_use"] = True

        # Build endpoint URL (non-streaming)
        endpoint = f"{self.config.base_url.rstrip('/')}/v1:rawPredict"

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "api-key": self.config.api_key,
        }

        # retries=1 => exactly one attempt, NO retry: a completion POST is
        # non-idempotent. Re-sending after the total timeout fires (i.e.
        # after Vertex may have already generated and billed the response) or
        # on a deterministic 4xx would double-bill and add latency; resilience
        # comes from the router's fallback chain (same policy as openai_compat).
        # The total is UPSTREAM_COMPLETION_TIMEOUT_S, as on the other adapters.
        async with self._upstream_slot():
            data = await self.http.json_post_with_retry(
                endpoint,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=completion_timeout_s()),
                retries=1,
            )

        if "Code" in data and "Error" in data:
            error_code = data.get("Code")
            error_msg = data.get("Error")
            logger.error(f"[CLAUDE UPSTREAM ERROR] Code: {error_code}, Error: {error_msg}")
            raise RuntimeError(f"Upstream API error: {error_msg}")

        content, tool_calls = parse_response_content(data.get("content", []))
        usage = parse_usage(data.get("usage", {}))
        finish_reason = map_stop_reason(data.get("stop_reason", "end_turn"))

        return self.format_response(
            content=content,
            model=self.config.id,
            usage=usage,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
        )

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncGenerator[str, None]:
        """Execute a streaming chat completion request.

        Yields SSE-formatted chunks compatible with OpenAI clients.
        """
        validated_params = self.validate_params(params)
        # One id for every chunk this stream builds, not a uuid4 per frame.
        completion_id = new_completion_id()

        # Build Claude-specific payload
        # Note: API uses Vertex AI style - model is in URL, not payload
        # Also: streaming is determined by endpoint, not "stream" parameter
        converted_msgs = self._convert_messages(await self._inline_remote_media(messages))
        payload: dict[str, Any] = {
            "anthropic_version": self.ANTHROPIC_VERSION,
            "messages": converted_msgs,
        }

        # Extract system prompt if present; otherwise derive from messages
        if params.get("system"):
            payload["system"] = params["system"]
        else:
            sys_text = self._extract_system(messages)
            if sys_text:
                payload["system"] = sys_text

        # Add validated parameters
        payload["max_tokens"] = validated_params.get("max_tokens", self.config.max_output_length)

        if "temperature" in validated_params:
            payload["temperature"] = validated_params["temperature"]

        if "top_p" in validated_params:
            payload["top_p"] = validated_params["top_p"]

        # top_k is never emitted by validate_params -- read the raw params
        # (same as openai_compat's supported-params passthrough).
        if "top_k" in params and "top_k" in self.config.supported_params:
            payload["top_k"] = params["top_k"]

        if "stop" in validated_params:
            payload["stop_sequences"] = validated_params["stop"]

        # Tools support
        if params.get("tools") and self.config.supports_tools:
            converted_tools = self._convert_tools(params["tools"])
            if converted_tools:
                payload["tools"] = converted_tools

                if params.get("tool_choice") or params.get("parallel_tool_calls") is False:
                    convert_tool_choice(params.get("tool_choice"), payload)
                    if params.get("parallel_tool_calls") is False:
                        choice = payload.get("tool_choice")
                        if choice is None:
                            choice = {"type": "auto"}
                            payload["tool_choice"] = choice
                        if choice.get("type") in {"auto", "any", "tool"}:
                            choice["disable_parallel_tool_use"] = True

        # Build endpoint URL (streaming)
        endpoint = f"{self.config.base_url.rstrip('/')}/v1:streamRawPredict"

        headers = {
            "Content-Type": "application/json",
            # Allow server to choose SSE or NDJSON; HTTP client will auto-detect
            "Accept": "*/*",
            "api-key": self.config.api_key,
        }

        total_content = ""
        input_tokens = 0
        output_tokens = 0
        cache_read_input_tokens = 0
        cache_creation_input_tokens = 0
        cache_read_reported = False
        finish_reason = "stop"

        accumulator = ToolCallAccumulator()
        saw_output = False
        # What thinking this stream leaves out may cost: the max_tokens sent.
        output_cap = dispatched_output_cap(
            payload, "max_tokens", route_limit=self.config.max_output_length
        )

        logger.debug(f"Starting stream to: {endpoint}")
        logger.debug(f"Payload summary: {json.dumps(self._summarize_messages(converted_msgs))}")

        slot = await self._acquire_upstream_slot()
        # What the concurrency limiter is told when the slot goes back. Neutral
        # by default so an exit neither branch below reaches — a client
        # disconnect closing this generator mid-stream — moves no AIMD state.
        upstream_outcome: int | None = None
        try:
            # Google Vertex API may return non-streaming JSON instead of SSE
            # Try to use ndjson mode which is more tolerant. No total timeout:
            # aiohttp applies one to reading the body too, and a fixed 120 s cut
            # off every generation still streaming at two minutes. stream_post
            # bounds opening the connection; the gateway bounds the request.
            async for line in self.http.stream_post(
                endpoint,
                json=payload,
                headers=headers,
                mode="auto",
            ):
                if not line.strip():
                    continue

                # Parse JSON line
                try:
                    chunk_data = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning(f"Failed to parse JSON: {line[:100]}")
                    continue

                # Check for upstream API errors
                if "Code" in chunk_data and "Error" in chunk_data:
                    error_code = chunk_data.get("Code")
                    error_msg = chunk_data.get("Error")
                    logger.error(f"[CLAUDE UPSTREAM ERROR] Code: {error_code}, Error: {error_msg}")
                    logger.error(
                        "[CLAUDE UPSTREAM ERROR] This is likely an issue with the API, not our code."
                    )
                    logger.error(
                        "[CLAUDE UPSTREAM ERROR] Falling back to non-streaming endpoint..."
                    )
                    # Raise exception to trigger fallback
                    raise RuntimeError(f"Upstream API error: {error_msg}")

                chunk_type = chunk_data.get("type")

                # Google Vertex API sometimes returns a complete "message" object instead of streaming chunks
                if chunk_type == "message":
                    # Extract content blocks - both text and tool_use
                    content_blocks = chunk_data.get("content", [])
                    full_text = ""
                    tool_calls_list = []

                    # Router emits initial role chunk; no need to track here.
                    for block in content_blocks:
                        block_type = block.get("type")
                        if block_type == "text":
                            full_text += block.get("text", "")
                        elif block_type == "tool_use":
                            # Convert Claude tool_use to OpenAI streaming format
                            # CRITICAL: Must include "index" field for streaming!
                            tool_call = {
                                "index": len(tool_calls_list),  # contiguous index within tool_calls
                                "id": block.get("id"),
                                "type": "function",
                                "function": {
                                    "name": block.get("name"),
                                    "arguments": json.dumps(block.get("input", {})),
                                },
                            }
                            tool_calls_list.append(tool_call)
                            logger.debug(
                                f"Found tool_use: {block.get('name')}, id: {block.get('id')}, index: {tool_call['index']}"
                            )

                    # Extract usage
                    usage_data = chunk_data.get("usage", {})
                    input_tokens = int(usage_data.get("input_tokens", 0) or 0)
                    output_tokens = int(usage_data.get("output_tokens", 0) or 0)
                    cache_read_input_tokens = int(usage_data.get("cache_read_input_tokens", 0) or 0)
                    cache_creation_input_tokens = int(
                        usage_data.get("cache_creation_input_tokens", 0) or 0
                    )
                    cache_read_reported = (
                        cache_read_reported or "cache_read_input_tokens" in usage_data
                    )
                    thinking_tokens = int(usage_data.get("thinking_tokens", 0) or 0)

                    # Yield content chunk if present
                    if full_text:
                        total_content = full_text
                        # Log full text length and preview for debugging
                        logger.debug(
                            f"Full text length: {len(full_text)}, preview: {full_text[:500]}"
                        )
                        logger.debug(f"Full text end: ...{full_text[-200:]}")
                        # Don't include role - router layer handles initial role chunk
                        yield self.format_stream_chunk(
                            full_text, self.config.id, completion_id=completion_id
                        )

                    # Map stop_reason
                    stop_reason = chunk_data.get("stop_reason", "end_turn")
                    finish_reason = self._map_stop_reason(stop_reason)

                    # If tools present
                    if tool_calls_list:
                        # Forward tool_calls to client per OpenAI streaming protocol
                        # Router layer handles initial role chunk, we just send tools
                        tool_chunk = self.format_tool_chunk(tool_calls_list, self.config.id)
                        logger.debug(f"Yielding {len(tool_calls_list)} tool calls")
                        yield tool_chunk

                        # Ensure finish_reason reflects tool_calls for OpenAI
                        # clients -- but never mask a "length" truncation.
                        if finish_reason in (None, "", "stop"):
                            finish_reason = "tool_calls"
                        finish_chunk = self.format_stream_chunk(
                            "",
                            self.config.id,
                            finish_reason=finish_reason,
                            completion_id=completion_id,
                        )
                        logger.debug(f"Yielding finish_reason={finish_reason}")
                        yield finish_chunk

                        # Send usage even for tool_calls to enable proper logging and billing
                        yield make_final_usage_chunk(
                            model=self.config.id,
                            messages=messages,
                            total_content=total_content,
                            prompt_tokens_override=(
                                input_tokens + cache_read_input_tokens + cache_creation_input_tokens
                            )
                            if input_tokens > 0
                            else None,
                            completion_tokens_override=output_tokens if output_tokens > 0 else None,
                            finish_reason=finish_reason,
                            provider=self.config.provider,
                            base_url=self.config.base_url,
                            cache_read_tokens=cache_read_input_tokens,
                            cache_write_tokens=cache_creation_input_tokens,
                            cache_read_reported=cache_read_reported,
                            reasoning_tokens=thinking_tokens,
                        )
                        upstream_outcome = 200
                        yield done_sentinel()
                        return

                    # Yield final usage chunk
                    yield make_final_usage_chunk(
                        model=self.config.id,
                        messages=messages,
                        total_content=total_content,
                        prompt_tokens_override=(
                            input_tokens + cache_read_input_tokens + cache_creation_input_tokens
                        )
                        if input_tokens > 0
                        else None,
                        completion_tokens_override=output_tokens if output_tokens > 0 else None,
                        finish_reason=finish_reason,
                        provider=self.config.provider,
                        base_url=self.config.base_url,
                        cache_read_tokens=cache_read_input_tokens,
                        cache_write_tokens=cache_creation_input_tokens,
                        cache_read_reported=cache_read_reported,
                        reasoning_tokens=thinking_tokens,
                    )
                    upstream_outcome = 200
                    yield done_sentinel()
                    return

                # Before the handler keeps a tool call's JSON back: a router
                # waiting on a first token must hear it now.
                if not saw_output and is_output_event(chunk_data):
                    saw_output = True
                    report_first_token(slot)

                # Normal streaming events — delegate to shared handler
                result = handle_stream_event(chunk_data, accumulator)

                if result.hidden_reasoning:
                    report_hidden_reasoning(output_cap)
                if result.input_tokens:
                    input_tokens = result.input_tokens
                if result.output_tokens:
                    output_tokens = result.output_tokens
                if result.cache_read_tokens:
                    cache_read_input_tokens = result.cache_read_tokens
                if result.cache_read_reported:
                    cache_read_reported = True
                if result.cache_write_tokens:
                    cache_creation_input_tokens = result.cache_write_tokens

                if result.text_delta:
                    total_content += result.text_delta
                    yield self.format_stream_chunk(
                        result.text_delta, self.config.id, completion_id=completion_id
                    )

                if result.finish_reason:
                    finish_reason = result.finish_reason

                if result.is_done:
                    break
            # Loop ran to completion or broke on ``is_done``: the upstream
            # answered, so the concurrency level it was asked to hold was fine.
            upstream_outcome = 200
        except Exception as e:
            upstream_outcome = outcome_status(e)
            logger.error(f"[CLAUDE STREAM ERROR] {type(e).__name__}: {e}")
            if isinstance(e, aiohttp.ClientResponseError):
                # Not ``e.request_info`` (nor ``repr(e)``, which embeds it): it
                # carries the request's headers, this adapter's ``api-key`` among them.
                logger.error(f"Response status: {e.status}, message: {e.message}")
                # Try to get detailed error message from attached error_body
                error_body = getattr(e, "error_body", None)
                if error_body:
                    logger.error(f"Response body: {error_body[:1000]}")
                else:
                    logger.error("Response body: No response body available")
            # Fail-fast: propagate error immediately instead of fallback
            raise
        finally:
            # The slot was held across the whole generation, not just the
            # response open. Released here so it comes back on every exit —
            # the two early returns above, the error path, and a client
            # disconnect that closes this generator mid-stream.
            slot.release(status_code=upstream_outcome)

        # Always emit collected tool calls, the final usage chunk, and [DONE]
        # after the upstream closes -- even if message_stop was never received
        # (truncated upstream). Otherwise the client sees a stream that ends
        # with no finish_reason/usage and the DB logs zero usage (mirrors
        # anthropic.py).
        completed_tools = accumulator.get_completed()
        if completed_tools:
            yield self.format_tool_chunk(completed_tools, self.config.id)
            # Do NOT override a "length" finish: a tool call truncated at
            # max_tokens must stay "length" so the client sees max_tokens
            # rather than a spuriously complete tool call.
            if finish_reason in (None, "", "stop"):
                finish_reason = "tool_calls"

        # Build and emit final usage chunk with _routing metadata
        usage_obj = build_final_usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read_input_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
            cache_read_reported=cache_read_reported,
        )
        final_chunk = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.config.id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
            "usage": usage_obj,
            "_routing": {
                "provider": self.config.provider,
                "base_url": self.config.base_url,
                "endpoint_id": getattr(self.config, "endpoint_id", None) or self.config.provider,
            },
        }
        yield f"data: {json.dumps(final_chunk)}\n\n"
        yield done_sentinel()

    def _convert_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Convert OpenAI-format messages to Claude format.

        Delegates to ``claude_format.convert_messages``.
        """
        return convert_messages(messages)

    def _convert_tools(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Convert OpenAI tool format to Claude tool format."""
        return convert_tools(tools)

    def _map_stop_reason(self, claude_stop_reason: str) -> str:
        """Map Claude's stop_reason to OpenAI's finish_reason."""
        return map_stop_reason(claude_stop_reason)

    def _extract_system(self, messages: list[dict[str, Any]]) -> str | None:
        """Extract system text from input messages if present."""
        return extract_system(messages)

    def _summarize_messages(self, msgs: list[dict[str, Any]]) -> dict[str, Any]:
        """Summarize message roles and block types for safe logging."""
        summary: list[dict[str, Any]] = []
        for m in msgs:
            role = m.get("role")
            content = m.get("content")
            kinds: list[str] = []
            if isinstance(content, list):
                for b in content[:10]:  # cap for safety
                    if isinstance(b, dict):
                        kinds.append(str(b.get("type", "?")))
                    else:
                        kinds.append(type(b).__name__)
            else:
                kinds.append("text")
            summary.append({"role": role, "blocks": kinds[:10]})
        return {"count": len(msgs), "messages": summary}
