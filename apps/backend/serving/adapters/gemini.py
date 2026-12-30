"""Google Gemini API adapter with cache and thinking token tracking."""

import base64
import json
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager
from typing import Any
from urllib.parse import unquote, unquote_to_bytes

import aiohttp

from serving.http import mask_sent_keys, stream_post_validated
from serving.protocols.request_limits import MAX_BODY_VALUES, text_values
from serving.protocols.structured_output import requested_format, with_instruction
from serving.stream import StreamChunk, done_sentinel, new_completion_id
from serving.utils import context as req_ctx
from serving.utils.token_utils import optional_token_count
from serving.utils.tokens import estimate_text_tokens
from serving.utils.tool_json import loads_tool_json

from .base import (
    BaseAdapter,
    UsageInfo,
    converts_client_body,
    estimate_request_prompt_tokens,
)
from .claude_format import MIME_TYPE_ALIASES
from .dispatch_watch import report_usage
from .openai_compat import (
    _INCOMPLETE_STREAM_ERROR,
    UpstreamStreamError,
    _stream_error_message,
    _stream_error_status,
    completion_timeout_s,
    idle_bounded,
)
from .upstream_limiter import (
    UpstreamSlot,
    acquire_single_key_slot,
    outcome_status,
    refusal_status,
    refusal_text,
    single_key_upstream_slot,
)

# What replacing the ``$ref``s of one request's tools may add. A few nested
# definitions that each name the next twice would otherwise grow without bound.
_MAX_REF_DEPTH = 20
_MAX_REF_CHARS = 1_000_000


class _SchemaRefs:
    """Replace the ``$ref``s and nullable unions of one tool's schema, which Gemini lacks."""

    def __init__(self, root: dict[str, Any], chars_left: int) -> None:
        self._root = root
        self._sizes: dict[str, int] = {}
        self.chars_left = chars_left

    def resolve(
        self, schema: dict[str, Any], open_refs: tuple[str, ...]
    ) -> tuple[dict[str, Any], tuple[str, ...]]:
        """Return ``schema`` with a type of its own, and the refs its children are inside.

        A keyword beside the ``$ref`` or the union, such as ``description``,
        wins over the one it leads to. A ref inside itself, or past the limits,
        keeps only its type and description, and an object becomes a string:
        Gemini refuses a nested object without properties.
        """
        schema = dict(schema)
        while True:
            if isinstance(ref := schema.get("$ref"), str):
                del schema["$ref"]
                target = self._target(ref)
                if not self._affords(ref, target, open_refs):
                    target = {k: target[k] for k in ("type", "description") if k in target}
                    if target.get("type") == "object":
                        target["type"] = "string"
                if len(open_refs) < _MAX_REF_DEPTH:  # at the limit no ref is followed any more
                    open_refs = (*open_refs, ref)
            elif "type" not in schema and (union := schema.get("anyOf") or schema.get("oneOf")):
                schema.pop("anyOf", None)
                schema.pop("oneOf", None)
                target = next(
                    (b for b in union if isinstance(b, dict) and b.get("type") != "null"), {}
                )
            else:
                return schema, open_refs
            # In place: a new dict would copy every keyword again for each nested union.
            for keyword, value in target.items():
                schema.setdefault(keyword, value)

    def _target(self, ref: str) -> dict[str, Any]:
        """Return the schema a local ``$ref`` such as ``#/$defs/Filter`` names, or an empty one."""
        if not ref.startswith("#"):
            return {}
        node: Any = self._root
        for part in ref[1:].split("/")[1:]:
            node = node.get(part.replace("~1", "/").replace("~0", "~"), {})
            if not isinstance(node, dict):
                return {}
        return node

    def _affords(self, ref: str, target: dict[str, Any], open_refs: tuple[str, ...]) -> bool:
        if ref in open_refs or len(open_refs) >= _MAX_REF_DEPTH or self.chars_left <= 0:
            return False
        if ref not in self._sizes:
            self._sizes[ref] = len(json.dumps(target))
        self.chars_left -= self._sizes[ref]
        return self.chars_left >= 0


def _usage_so_far(
    *,
    prompt_tokens: Any,
    completion_tokens: Any,
    total_tokens: Any,
    reasoning_tokens: Any,
    cached_tokens: Any,
) -> dict[str, int] | None:
    """A stream's usage metadata so far, OpenAI-shaped; None before it counts the prompt.

    Only the counts the upstream reported, never raising on a malformed one.
    ``thoughtsTokenCount`` is ``reasoning_tokens``, apart from the answer's
    ``candidatesTokenCount``: billing adds the two unless the total says the
    completion already includes it (``storage.utils.billable_output_tokens``).
    """
    prompt = optional_token_count(prompt_tokens)
    if not prompt:
        return None
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": optional_token_count(completion_tokens) or 0,
    }
    for key, value in (
        ("total_tokens", total_tokens),
        ("reasoning_tokens", reasoning_tokens),
        ("cache_read_tokens", cached_tokens),
    ):
        count = optional_token_count(value)
        if count is not None and (count or key != "total_tokens"):
            usage[key] = count
    return usage


#: Gemini's ``finishReason`` as OpenAI's ``finish_reason``; any other is "stop".
_FINISH_REASONS = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
    "OTHER": "stop",
}


def _prompt_blocked(data: dict[str, Any]) -> bool:
    """Whether Gemini refused the prompt itself: an answer with no candidates, not a fault."""
    feedback = data.get("promptFeedback")
    return isinstance(feedback, dict) and bool(feedback.get("blockReason"))


def _image_part(block: dict[str, Any]) -> dict[str, Any] | None:
    """An ``image_url`` block as a Gemini part; None for one without a URL or data.

    Only a ``data:`` URL holds the image. For any other the model is told that
    it is missing, rather than left to answer as if none had been sent.
    """
    image_url = block.get("image_url")
    url = image_url.get("url") if isinstance(image_url, dict) else image_url
    if not url:
        return None
    header, comma, data = url.partition(",")
    if not comma or header[:5].lower() != "data:":
        return {"text": "[Image not attached: only a data: URL can be sent to this model]"}
    if not data:
        return None
    media_type, *options = [field.strip().lower() for field in header[5:].split(";")]
    if "base64" not in options:
        data = base64.b64encode(unquote_to_bytes(data)).decode("ascii")
    elif "%" in data:
        data = unquote(data)
    media_type = MIME_TYPE_ALIASES.get(media_type, media_type) or "image/jpeg"
    return {"inlineData": {"mimeType": media_type, "data": data}}


class GeminiAdapter(BaseAdapter):
    """Adapter for Google Gemini 2.0/2.5 models.

    This adapter translates OpenAI-style chat messages to Google
    Generative Language API payloads. It is defensive about Cursor/
    OpenAI rich message payloads: a user turn keeps its text and its
    inline images, any other turn only its text, and empty/None values are
    skipped to avoid 400 Bad Request errors from the Gemini endpoints.
    """

    @converts_client_body
    def _convert_messages_to_gemini(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        """Convert OpenAI-style messages into Gemini request body.

        - Flattens Cursor/OpenAI rich content into plain text, and sends a user
          turn's ``data:`` images as ``inlineData``.
        - Skips empty/None parts to satisfy Gemini validation.
        - Maps roles: user -> "user", assistant -> "model".
        - Collects a systemInstruction with an explicit system role.
        """

        def _extract_text(content: Any) -> str:
            """Extract a best-effort text string from mixed content.

            Handles cases where content is a list of blocks (OpenAI style),
            a single mapping, or a primitive. Non-textual blocks (images,
            tool call metadata) are ignored. Dicts without a clear text
            field are JSON-serialized to preserve debugging signal.
            """
            if content is None:
                return ""
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                texts: list[str] = []
                for item in content:
                    if isinstance(item, str):
                        texts.append(item)
                    elif isinstance(item, dict):
                        # OpenAI format blocks
                        t = item.get("text") if "text" in item else None
                        # Some clients nest as {"type": "text", "text": "..."}
                        if t is None and item.get("type") == "text":
                            t = item.get("text")
                        if isinstance(t, str) and t:
                            texts.append(t)
                return "\n".join([s for s in texts if s])
            if isinstance(content, dict):
                if isinstance(content.get("text"), str):
                    return content["text"]
                # Fallback: JSON-serialize for debuggability
                try:
                    return json.dumps(content, ensure_ascii=False)
                except Exception:
                    return str(content)
            return str(content)

        def _user_parts(content: Any) -> list[dict[str, Any]]:
            """A user turn's parts: its text, and its images where they stand in it."""
            parts: list[dict[str, Any]] = []
            text_items: list[Any] = []

            def flush_text() -> None:
                if text := _extract_text(text_items):
                    parts.append({"text": text})
                text_items.clear()

            if isinstance(content, dict) and content.get("type") == "image_url":
                content = [content]
            if not isinstance(content, list):
                text = _extract_text(content)
                return [{"text": text}] if text else []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "image_url":
                    image = _image_part(item)
                    if image is not None:
                        flush_text()
                        parts.append(image)
                else:
                    text_items.append(item)
            flush_text()
            return parts

        # Every system message, in order: one turn's instructions must not
        # silently replace an earlier one's (the Claude conversion joins them too).
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        # Map an assistant tool_call id -> function name so a later role:"tool"
        # message can name its functionResponse to match the prior functionCall.
        tool_call_names: dict[str, str] = {}
        # What the tool results decoded so far hold (request_limits.text_values).
        result_values = 0

        for msg in messages:
            role = msg.get("role")
            raw_content = msg.get("content")

            if role == "system":
                text = _extract_text(raw_content)
                if text:
                    system_parts.append(text)
                continue

            if role == "user":
                parts = _user_parts(raw_content)
                if parts:
                    contents.append({"role": "user", "parts": parts})
                continue

            if role == "assistant":
                text = _extract_text(raw_content)
                parts = []
                if text:
                    parts.append({"text": text})
                # Assistant turns may carry tool_calls with content=None. Emit one
                # Gemini functionCall part per call so the following functionResponse
                # has a matching call; otherwise Gemini 400s on every post-tool turn.
                for tool_call in msg.get("tool_calls") or []:
                    if not isinstance(tool_call, dict):
                        continue
                    fn = tool_call.get("function") or {}
                    fn_name = fn.get("name")
                    if not fn_name:
                        continue
                    call_id = tool_call.get("id")
                    if call_id:
                        tool_call_names[call_id] = fn_name
                    # Parse arguments defensively; bad/empty JSON -> {}.
                    raw_args = fn.get("arguments")
                    if isinstance(raw_args, dict):
                        args_obj = raw_args
                    else:
                        try:
                            args_obj = loads_tool_json(raw_args) if raw_args else {}
                        except Exception:
                            args_obj = {}
                    if not isinstance(args_obj, dict):
                        args_obj = {}
                    parts.append({"functionCall": {"name": fn_name, "args": args_obj}})
                if parts:
                    contents.append({"role": "model", "parts": parts})
                continue

            if role == "tool":
                # Map OpenAI tool result to Gemini functionResponse part. OpenAI
                # clients send tool_call_id (not name); resolve the function name
                # from the matching prior tool_call so Gemini can pair them.
                name = tool_call_names.get(msg.get("tool_call_id")) or msg.get("name") or "tool"
                # Try to parse JSON content; fall back to string
                response_payload: Any
                if isinstance(raw_content, dict):
                    response_payload = raw_content
                elif isinstance(raw_content, list):
                    # OpenAI content parts: the result is their text.
                    response_payload = "".join(
                        part.get("text") or ""
                        for part in raw_content
                        if isinstance(part, dict) and part.get("type") == "text"
                    )
                else:
                    result = raw_content or "{}"
                    try:
                        # Together the decoded results hold no more values than a
                        # request body may; one that would pass that stays text.
                        values = result_values + text_values(result)
                        if values <= MAX_BODY_VALUES:
                            result_values = values
                            response_payload = loads_tool_json(result)
                        else:
                            response_payload = result
                    except Exception:
                        response_payload = str(raw_content) if raw_content is not None else ""
                # FunctionResponse.response is a Struct: Gemini refuses an array
                # or a scalar there with 400, so any other value is wrapped.
                if not isinstance(response_payload, dict):
                    response_payload = {"output": response_payload}
                part = {"functionResponse": {"name": name, "response": response_payload}}
                # The results of one turn's parallel calls answer it together:
                # Gemini refuses a function-response content with fewer parts
                # than the turn had calls, so a result following another joins
                # its content rather than starting one of its own.
                # Only this branch writes such parts, so the last one speaks for all.
                if contents and "functionResponse" in contents[-1]["parts"][-1]:
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
                continue

        request_body: dict[str, Any] = {"contents": contents}
        system_instruction = "\n\n".join(system_parts)
        if system_instruction:
            request_body["systemInstruction"] = {
                "role": "system",
                "parts": [{"text": system_instruction}],
            }

        return request_body

    def _apply_generation_config(self, params: dict[str, Any]) -> dict[str, Any]:
        config = {}

        validated = self.validate_params(params)
        if "max_tokens" in validated:
            config["maxOutputTokens"] = validated["max_tokens"]

        if "temperature" in params:
            config["temperature"] = params["temperature"]

        if "top_p" in params:
            config["topP"] = params["top_p"]

        if "top_k" in params:
            # Keep within Gemini's accepted range if set.
            try:
                tk = int(params["top_k"])  # defensive cast
                if tk >= 1:
                    config["topK"] = tk
            except Exception:
                pass

        if "stop" in params:
            config["stopSequences"] = (
                params["stop"] if isinstance(params["stop"], list) else [params["stop"]]
            )

        if params.get("response_format", {}).get("type") == "json_object":
            config["responseMimeType"] = "application/json"

        return config

    @converts_client_body
    def _convert_tools(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Convert OpenAI tool definitions to Gemini functionDeclarations.

        - Consolidates all functions into a single Tool object.
        - Ensures array schemas include an ``items`` field to satisfy
          Gemini validation (avoids 400 INVALID_ARGUMENT on arrays).
        - Recursively maps nested object/array schemas and preserves
          useful keywords like ``enum``, ``description``, ``default``.
        - Replaces local ``$ref``s and nullable unions, as Pydantic writes them.
        """

        def _to_gemini_schema(
            schema: dict[str, Any], refs: _SchemaRefs, open_refs: tuple[str, ...] = ()
        ) -> dict[str, Any]:
            """Recursively normalize OpenAI JSON schema to Gemini-compatible."""
            if not isinstance(schema, dict):
                return {"type": "string"}
            schema, open_refs = refs.resolve(schema, open_refs)

            out: dict[str, Any] = {}

            # Basic type mapping with fallback
            typ = schema.get("type")
            if isinstance(typ, list):
                # Simplify union types by preferring first; Gemini schema is
                # conservative. If "null" is included, ignore it.
                typ = next((t for t in typ if t != "null"), typ[0] if typ else None)
            if not isinstance(typ, str):
                typ = "string"
            out["type"] = typ

            # Preserve common annotations
            if "description" in schema:
                out["description"] = schema["description"]
            enum = schema.get("enum")
            # Gemini's enum holds strings only.
            if isinstance(enum, list) and enum and all(isinstance(v, str) for v in enum):
                out["enum"] = enum
            if "default" in schema:
                out["default"] = schema["default"]
            for k in ("minimum", "maximum", "minLength", "maxLength", "pattern"):
                if k in schema:
                    out[k] = schema[k]

            # Nested structures
            if typ == "object":
                props = schema.get("properties") or {}
                out_props: dict[str, Any] = {}
                for name, subschema in props.items():
                    out_props[name] = _to_gemini_schema(subschema, refs, open_refs)
                out["properties"] = out_props
                req = schema.get("required") or []
                if req:
                    out["required"] = req
            elif typ == "array":
                items = schema.get("items")
                # Gemini requires items; default to string if absent
                out["items"] = (
                    _to_gemini_schema(items, refs, open_refs)
                    if isinstance(items, dict)
                    else {"type": "string"}
                )
                # Optional: minItems/maxItems (Gemini has no uniqueItems)
                for k in ("minItems", "maxItems"):
                    if k in schema:
                        out[k] = schema[k]

            return out

        declarations: list[dict[str, Any]] = []
        chars_left = _MAX_REF_CHARS
        for tool in tools:
            if tool.get("type") != "function":
                continue
            func = tool.get("function", {})
            if not func or not func.get("name"):
                continue
            gemini_func: dict[str, Any] = {
                "name": func["name"],
                "description": func.get("description", ""),
            }

            if "parameters" in func and isinstance(func["parameters"], dict):
                params_schema = func["parameters"] or {}
                refs = _SchemaRefs(params_schema, chars_left)
                gemini_func["parameters"] = _to_gemini_schema(params_schema, refs) or {
                    "type": "object",
                    "properties": {},
                }
                chars_left = refs.chars_left

            declarations.append(gemini_func)

        return [{"functionDeclarations": declarations}] if declarations else []

    @converts_client_body
    def _apply_tool_config(self, params: dict[str, Any]) -> dict[str, Any]:
        """Translate OpenAI tool_choice to Gemini toolConfig when applicable."""
        tool_choice = params.get("tool_choice")
        if not tool_choice:
            return {}

        cfg: dict[str, Any] = {}
        if isinstance(tool_choice, str):
            if tool_choice.lower() == "none":
                cfg = {"functionCallingConfig": {"mode": "NONE"}}
            elif tool_choice.lower() in ("required", "any"):
                # OpenAI "required": the model must call some tool. Gemini's
                # default (AUTO) would let it answer in text instead.
                cfg = {"functionCallingConfig": {"mode": "ANY"}}
            # "auto" and other strings map to default behavior; skip
        elif isinstance(tool_choice, dict):
            # Expect {"type":"function","function":{"name":"..."}}
            fn = tool_choice.get("function", {}) if tool_choice.get("type") == "function" else {}
            name = fn.get("name")
            if name:
                cfg = {
                    "functionCallingConfig": {
                        "mode": "ANY",
                        "allowedFunctionNames": [name],
                    }
                }

        return {"toolConfig": cfg} if cfg else {}

    def _request_body(
        self, messages: list[dict[str, Any]], params: dict[str, Any]
    ) -> dict[str, Any]:
        """Build the ``generateContent`` body of a chat request."""
        wanted = requested_format(params)
        if wanted is not None and wanted.kind != "json_object":
            # The schema is not forwarded, so the prompt describes it instead.
            messages = with_instruction(messages, wanted)
        request_body = self._convert_messages_to_gemini(messages)

        generation_config = self._apply_generation_config(params)
        if generation_config:
            request_body["generationConfig"] = generation_config

        if params.get("tools"):
            request_body["tools"] = self._convert_tools(params["tools"])
        # Optional tool choice mapping
        tool_cfg = self._apply_tool_config(params)
        if tool_cfg:
            request_body.update(tool_cfg)
        return request_body

    def _auth_headers(self) -> dict[str, str]:
        """Return the header carrying the API key.

        Not the ``?key=`` query parameter the API also accepts: aiohttp renders
        the request URL into ``str()`` of every error it raises, and that text
        reaches logs and the request log's routing metadata.
        """
        return {"x-goog-api-key": self.config.api_key} if self.config.api_key else {}

    async def _acquire_upstream_slot(self) -> UpstreamSlot:
        """Take an outbound concurrency slot for this single-key endpoint."""
        return await acquire_single_key_slot(self.config)

    def _upstream_slot(self) -> AbstractAsyncContextManager[UpstreamSlot]:
        """Return an ``async with`` guard around :meth:`_acquire_upstream_slot`."""
        return single_key_upstream_slot(self.config)

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        """Execute non-streaming chat completion with thinking and cache token extraction."""
        request_body = self._request_body(messages, params)

        # Use provider_model_id if available, otherwise fall back to config.id
        model_name = getattr(self.config, "provider_model_id", None) or self.config.id
        url = f"{self.config.base_url}/models/{model_name}:generateContent"

        async with self._upstream_slot():
            req_ctx.validate_upstream_send(self, api_key=self.config.api_key)
            data = await self.http.json_post(
                url,
                json=request_body,
                headers=self._auth_headers(),
                timeout=aiohttp.ClientTimeout(total=completion_timeout_s()),
            )

        if data.get("candidates"):
            candidate = data["candidates"][0]
        elif _prompt_blocked(data):
            candidate = {"finishReason": "SAFETY"}
        else:
            raise ValueError(f"Unexpected Gemini response structure: {json.dumps(data)}")

        # A finished candidate may have no content or parts: the model hit
        # MAX_TOKENS while thinking, or the answer was filtered. The answer is
        # empty then, and its usage is billed.
        if "content" not in candidate and not candidate.get("finishReason"):
            shown = mask_sent_keys(json.dumps(candidate), self._auth_headers())
            raise ValueError(f"No content in candidate: {shown}")

        content_parts = (candidate.get("content") or {}).get("parts", [])

        text_content = ""
        tool_calls = []

        for part in content_parts:
            if "text" in part:
                text_content += part["text"]
            elif "functionCall" in part:
                func_call = part["functionCall"]
                # IDs must be unique per call: parallel calls arrive in the
                # same parts array (and same millisecond), so a timestamp id
                # would collide and mispair role:"tool" results.
                tool_calls.append(
                    {
                        "id": f"call_{uuid.uuid4().hex}",
                        "type": "function",
                        "function": {
                            "name": func_call["name"],
                            "arguments": json.dumps(func_call.get("args", {})),
                        },
                    }
                )

        # What an estimate of the output counts: the answer and its tool calls.
        output_text = text_content + "".join(
            call["function"]["name"] + call["function"]["arguments"] for call in tool_calls
        )

        if "usageMetadata" in data:
            usage_meta = data["usageMetadata"]
            # Handle different field names in different API versions
            prompt_tokens = usage_meta.get("promptTokenCount", 0)
            total_tokens = usage_meta.get("totalTokenCount", 0)
            cached_tokens = usage_meta.get("cachedContentTokenCount", 0)

            # Preview models may not include candidatesTokenCount
            # In that case, calculate it from total - prompt - thoughts
            completion_tokens = usage_meta.get("candidatesTokenCount")
            reasoning_tokens = usage_meta.get("thoughtsTokenCount", 0)
            if completion_tokens is None:
                # Calculate completion tokens: total - prompt - thoughts
                calculated = total_tokens - prompt_tokens - reasoning_tokens
                # Validate calculation: fallback to estimation if invalid or zero with content
                if calculated > 0:
                    completion_tokens = calculated
                elif calculated == 0 and output_text:
                    # Edge case: totalTokenCount=0 but the model answered
                    # This means usage metadata is incomplete, estimate from response
                    completion_tokens = estimate_text_tokens(output_text)
                    total_tokens = prompt_tokens + int(completion_tokens) + reasoning_tokens
                elif calculated < 0:
                    # totalTokenCount missing or incomplete, estimate from response
                    completion_tokens = estimate_text_tokens(output_text)
                    # Recalculate total if it was missing
                    if total_tokens == 0:
                        total_tokens = prompt_tokens + int(completion_tokens) + reasoning_tokens
                else:
                    # calculated == 0 and no output, legitimately empty
                    completion_tokens = 0

            usage = UsageInfo(
                prompt_tokens=int(prompt_tokens),
                completion_tokens=int(completion_tokens),
                total_tokens=int(total_tokens),
                reasoning_tokens=int(reasoning_tokens),
                cache_read_tokens=int(cached_tokens),  # Gemini: cached tokens are read from cache
                cache_read_reported="cachedContentTokenCount" in usage_meta,
                reasoning_reported="thoughtsTokenCount" in usage_meta,
            )
        else:
            prompt_tokens = estimate_request_prompt_tokens(messages, params.get("tools"))
            completion_tokens = estimate_text_tokens(output_text)
            usage = UsageInfo(
                prompt_tokens=int(prompt_tokens),
                completion_tokens=int(completion_tokens),
                total_tokens=int(prompt_tokens + completion_tokens),
            )

        finish_reason = _FINISH_REASONS.get(candidate.get("finishReason", "STOP"), "stop")
        # Gemini reports STOP for successful tool calls; OpenAI clients expect
        # "tool_calls". Never mask "length"/"content_filter" (truncated calls
        # must stay "length" -- same policy as openai_compat / the stream path).
        if tool_calls and finish_reason == "stop":
            finish_reason = "tool_calls"

        return self.format_response(
            content=text_content,
            model=self.config.id,
            usage=usage,
            tool_calls=tool_calls if tool_calls else None,
            finish_reason=finish_reason,
        )

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[StreamChunk, None]:
        """Execute streaming chat completion with thinking and cache token extraction."""
        # One id for every chunk this stream builds, not a uuid4 per frame.
        completion_id = new_completion_id()
        request_body = self._request_body(messages, params)

        # Use provider_model_id if available, otherwise fall back to config.id
        model_name = getattr(self.config, "provider_model_id", None) or self.config.id
        # Prefer SSE for reliable incremental tokens with Gemini; add alt=sse.
        url = f"{self.config.base_url}/models/{model_name}:streamGenerateContent?alt=sse"

        total_content = ""
        # Tool-call names and arguments, for the usage estimate alone.
        tool_text = ""
        prompt_tokens: int | None = None
        reasoning_tokens = 0
        reasoning_reported = False
        cached_tokens = 0
        cache_read_reported = False
        completion_tokens_upstream: int | None = None
        total_tokens_upstream = 0
        finish_reason_raw = "STOP"
        has_function_call = False
        tool_call_count = 0
        # Whether the upstream said the generation ended: a finishReason, a
        # blocked prompt, or [DONE]. A body that closes without one was cut short.
        saw_end = False

        # Auto-detect upstream streaming format (SSE vs NDJSON) and parse both.
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            **self._auth_headers(),
        }
        slot = await self._acquire_upstream_slot()
        # What the concurrency limiter is told when the slot goes back.
        # Neutral by default so an exit neither branch below reaches -- a
        # client disconnect closing this generator mid-stream -- moves no
        # AIMD state.
        upstream_outcome: int | None = None
        try:
            async for line in idle_bounded(
                stream_post_validated(
                    self.http,
                    url,
                    json=request_body,
                    headers=headers,
                    mode="auto",
                    before_attempt=lambda: req_ctx.validate_upstream_send(
                        self, api_key=self.config.api_key
                    ),
                ),
                self.config,
            ):
                if not line:
                    continue
                try:
                    # Accept either raw JSON line or SSE 'data: ' prefixed line.
                    raw = line[6:] if line.startswith("data: ") else line
                    if raw.strip() == "[DONE]":
                        saw_end = True
                        break
                    data = json.loads(raw)

                    # An error frame ends the stream with the upstream's own
                    # reason, e.g. a 503 "model is overloaded" mid-generation.
                    if isinstance(data, dict) and data.get("error"):
                        error = data["error"]
                        raise UpstreamStreamError(
                            mask_sent_keys(_stream_error_message(error), headers),
                            _stream_error_status(error),
                            refusal_text(error),
                        )
                    if _prompt_blocked(data):
                        finish_reason_raw = "SAFETY"
                        saw_end = True

                    # Every frame's usage metadata counts everything so far,
                    # the thinking the answer never shows included. Read before
                    # the frame's output is yielded, and reported then, so a
                    # stream the client leaves after this frame is billed these
                    # counts (dispatch_watch.report_usage); the final usage
                    # chunk below carries the last of them.
                    if isinstance(usage_meta := data.get("usageMetadata"), dict):
                        prompt_tokens = usage_meta.get("promptTokenCount", prompt_tokens)
                        reasoning_tokens = usage_meta.get("thoughtsTokenCount", reasoning_tokens)
                        reasoning_reported = (
                            reasoning_reported or "thoughtsTokenCount" in usage_meta
                        )
                        cached_tokens = usage_meta.get("cachedContentTokenCount", cached_tokens)
                        cache_read_reported = (
                            cache_read_reported or "cachedContentTokenCount" in usage_meta
                        )
                        completion_tokens_upstream = usage_meta.get(
                            "candidatesTokenCount", completion_tokens_upstream
                        )
                        total_tokens_upstream = usage_meta.get(
                            "totalTokenCount", total_tokens_upstream
                        )
                        usage_so_far = _usage_so_far(
                            prompt_tokens=prompt_tokens,
                            completion_tokens=completion_tokens_upstream,
                            total_tokens=total_tokens_upstream,
                            reasoning_tokens=reasoning_tokens if reasoning_reported else None,
                            cached_tokens=cached_tokens if cache_read_reported else None,
                        )
                        if usage_so_far is not None:
                            report_usage(usage_so_far)

                    emitted_any = False
                    # Reset per-frame: not every frame carries a candidate (blocked
                    # prompts, usage-only, or in-band error frames), and a stale value
                    # from a prior frame must not leak into the late finishReason guard.
                    candidate = None
                    if data.get("candidates"):
                        candidate = data["candidates"][0]

                        # Track finish reason from upstream
                        if candidate.get("finishReason"):
                            finish_reason_raw = candidate["finishReason"]
                            saw_end = True

                        # Handle case where content or parts might be missing
                        if "content" not in candidate:
                            # Some events might carry top-level incremental text
                            # without nesting into content/parts. Fall back below.
                            content_parts = []
                        else:
                            content_parts = candidate["content"].get("parts", [])

                        for part in content_parts:
                            if "text" in part:
                                text = part["text"]
                                total_content += text
                                yield self.format_stream_chunk(
                                    text, self.config.id, completion_id=completion_id
                                )
                                emitted_any = True
                            elif "functionCall" in part:
                                # Mark that we detected a function call
                                has_function_call = True

                                func_call = part["functionCall"]
                                name = func_call.get("name")
                                args_obj = func_call.get("args", {})
                                try:
                                    args_str = json.dumps(args_obj)
                                except Exception:
                                    args_str = "{}"
                                # Emit OpenAI-compatible tool_calls delta
                                # Note: Gemini returns complete functionCall in one chunk,
                                # unlike incremental streaming. We still follow OpenAI spec.
                                # Clients accumulate streamed tool calls by `index`, so
                                # parallel calls need distinct, increasing indices (a
                                # constant 0 merges them into one corrupted call), and
                                # ids must be unique (same-millisecond timestamps
                                # collide).
                                chunk = {
                                    "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
                                    "object": "chat.completion.chunk",
                                    "created": int(time.time()),
                                    "model": self.config.id,
                                    "choices": [
                                        {
                                            "index": 0,
                                            "delta": {
                                                "tool_calls": [
                                                    {
                                                        "index": tool_call_count,
                                                        "id": f"call_{uuid.uuid4().hex}",
                                                        "type": "function",
                                                        "function": {
                                                            "name": name or "",
                                                            "arguments": args_str,
                                                        },
                                                    }
                                                ]
                                            },
                                            "finish_reason": None,
                                        }
                                    ],
                                }
                                tool_call_count += 1
                                tool_text += (name or "") + args_str
                                yield chunk
                                emitted_any = True

                    # Fallbacks: some frames surface incremental text at top-level
                    if not emitted_any:
                        for key in ("text", "deltaText", "partialText"):
                            if isinstance(data.get(key), str) and data[key]:
                                t = data[key]
                                total_content += t
                                yield self.format_stream_chunk(
                                    t, self.config.id, completion_id=completion_id
                                )
                                emitted_any = True
                                break

                    # Handle empty content case (e.g., after tool execution)
                    # When Gemini returns finishReason with empty content, we should still
                    # emit at least one chunk to signal the response has started/completed
                    if not emitted_any and candidate and candidate.get("finishReason"):
                        # Emit an empty content delta to satisfy client expectations
                        yield self.format_stream_chunk(
                            "", self.config.id, completion_id=completion_id
                        )
                        emitted_any = True

                except json.JSONDecodeError:
                    continue
            if not saw_end:
                # A clean close is no proof the generation finished: report it,
                # as openai_compat does, rather than end a cut-off answer as stop.
                raise aiohttp.ClientError(_INCOMPLETE_STREAM_ERROR)
            # Loop ran to completion or broke on [DONE]: the upstream
            # answered, so the concurrency level it was asked to hold was
            # fine.
            upstream_outcome = 200
        except Exception as exc:
            # An error frame names its status; a 429 one shrinks the limit.
            upstream_outcome = (
                refusal_status(exc.status, exc.refusal)
                if isinstance(exc, UpstreamStreamError)
                else outcome_status(exc)
            )
            raise
        finally:
            # Held across the whole generation, not just the response open,
            # so it comes back on every exit path this ``finally`` covers.
            slot.release(status_code=upstream_outcome)

        # A reported zero is authoritative, even for a tool-only answer.
        final_prompt_tokens = optional_token_count(prompt_tokens)
        if final_prompt_tokens is None:
            final_prompt_tokens = estimate_request_prompt_tokens(messages, params.get("tools"))

        final_completion_tokens = optional_token_count(completion_tokens_upstream)
        if final_completion_tokens is None:
            final_completion_tokens = estimate_text_tokens(total_content + tool_text)

        if total_tokens_upstream > 0:
            final_total_tokens = total_tokens_upstream
        else:
            # Calculate: prompt + completion + reasoning
            final_total_tokens = final_prompt_tokens + final_completion_tokens + reasoning_tokens

        # Map finish_reason from Gemini to OpenAI format
        # Note: Gemini returns "STOP" for successful tool calls, but OpenAI protocol
        # requires finish_reason="tool_calls" when tool_calls are present in the response.
        mapped_finish_reason = _FINISH_REASONS.get(finish_reason_raw, "stop")

        # Override finish_reason to "tool_calls" if we emitted tool_calls in this
        # response (Gemini reports STOP for successful tool calls). Do NOT
        # override a "length"/"content_filter" finish -- a tool call truncated at
        # max_tokens must stay "length" so the client sees the truncation rather
        # than a spuriously complete call (same policy as openai_compat).
        if has_function_call and mapped_finish_reason == "stop":
            mapped_finish_reason = "tool_calls"

        # Build final usage chunk
        usage_chunk = {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.config.id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": mapped_finish_reason}],
            "usage": {
                "prompt_tokens": int(final_prompt_tokens),
                "completion_tokens": int(final_completion_tokens),
                "total_tokens": int(final_total_tokens),
            },
        }

        # Add optional fields for OpenAI compatibility
        if reasoning_reported or reasoning_tokens > 0:
            usage_chunk["usage"]["reasoning_tokens"] = int(reasoning_tokens)
        if cache_read_reported or cached_tokens > 0:
            usage_chunk["usage"]["cache_read_tokens"] = int(cached_tokens)

        yield usage_chunk
        yield done_sentinel()
