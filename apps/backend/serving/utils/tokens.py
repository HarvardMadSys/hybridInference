"""Token estimation utilities used across serving components.

This module centralizes token counting logic so that adapters, streaming
formatters, and rate limiters share the same estimation behavior.
"""

from __future__ import annotations

import asyncio
import bisect
import concurrent.futures
import contextlib
import contextvars
import functools
import itertools
import json
import math
import random
import threading
import time
from typing import TYPE_CHECKING, Any, TypeVar

import tiktoken

from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

logger = get_logger(__name__)

T = TypeVar("T")

_ENCODING_NAME = "cl100k_base"


#: How long a failed load is left alone where no loader runs, and the longest
#: the loader waits between two attempts.
_LOAD_RETRY_SECONDS = 60.0
_LOADER_MAX_BACKOFF_SECONDS = 300.0
_LOADER_FIRST_BACKOFF_SECONDS = 5.0

# The encoding once it is loaded, the loader while one is running, and when a
# caller may try again after its own load failed.
_encoding: tiktoken.Encoding | None = None
_loader: _EncodingLoader | None = None
_retry_at = 0.0


class _EncodingLoader:
    """Loads the encoding in a daemon thread, retrying until it has it or is stopped.

    tiktoken reads the encoding's file from its cache directory or downloads
    it, with no timeout. A thread of its own rather than an executor's: the
    interpreter waits for an executor's threads when it exits, and a download
    that hangs would hold the exit up.
    """

    def __init__(self) -> None:
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, name="tiktoken-loader", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()

    def _run(self) -> None:
        global _encoding
        delay = _LOADER_FIRST_BACKOFF_SECONDS
        warned = False
        while not self._stopped.is_set():
            try:
                encoding = tiktoken.get_encoding(_ENCODING_NAME)
            except Exception as exc:
                if not warned:
                    _warn_not_loaded(exc)
                    warned = True
                self._stopped.wait(delay)
                delay = min(delay * 2, _LOADER_MAX_BACKOFF_SECONDS)
                continue
            if not self._stopped.is_set():
                _encoding = encoding
                if warned:
                    logger.info("The tiktoken encoding is loaded; token estimates use it again")
            return


def _warn_not_loaded(exc: Exception) -> None:
    logger.warning(
        "Could not load the tiktoken encoding %s (%s: %s); token estimates count "
        "4 bytes of UTF-8 per token until it loads",
        _ENCODING_NAME,
        type(exc).__name__,
        exc,
    )


def start_encoding_loader() -> None:
    """Load the encoding in the background, as the gateway does while it starts.

    Until :func:`stop_encoding_loader`, estimates never load it themselves:
    they run on the event loop, which a load would block for as long as its
    download takes, and they use the byte heuristic until the loader is done.
    """
    global _loader
    if _encoding is not None or _loader is not None:
        return
    _loader = _EncodingLoader()
    _loader.start()


def stop_encoding_loader() -> None:
    """Stop the loader, without waiting for a download it is in the middle of."""
    global _loader
    if _loader is not None:
        _loader.stop()
        _loader = None


def _get_tiktoken_encoding() -> tiktoken.Encoding | None:
    """The encoding, or None while it is not available. Never raises.

    With no loader running (scripts, tests) it is loaded here; a load that
    fails is not tried again for :data:`_LOAD_RETRY_SECONDS`. With one running,
    this must not even ask tiktoken: ``get_encoding`` takes a lock the loader
    holds for the whole download.
    """
    global _encoding, _retry_at
    if _encoding is not None or _loader is not None:
        return _encoding
    if time.monotonic() < _retry_at:
        return None
    try:
        _encoding = tiktoken.get_encoding(_ENCODING_NAME)
    except Exception as exc:
        _retry_at = time.monotonic() + _LOAD_RETRY_SECONDS
        _warn_not_loaded(exc)
    return _encoding


# Passed to every ``Encoding.encode()`` call in this module.
#
# tiktoken defaults to ``disallowed_special="all"``, which raises ``ValueError``
# on any input containing the *literal text* of a special token for the
# encoding (for cl100k_base: ``<|endoftext|>``, ``<|endofprompt|>`` and the
# ``<|fim_*|>`` trio). That text is entirely user-controlled -- pasting a
# tokenizer doc, a prompt-engineering article, or training-data samples is
# enough to trip it.
#
# An empty tuple means "treat special-token text as ordinary text", which is
# the only correct choice here: this module *estimates* token counts for usage
# accounting, cost, rate limits and routing size hints. It never constructs
# model input, so there is nothing for a real special token to control and
# nothing to defend against -- the literal characters are just characters.
#
# Do NOT "harden" this back to the default. Doing so turns a user's paste into
# a gateway-side crash: the streaming usage-fallback path runs *after* the
# whole answer has been forwarded to the client, so the request is delivered
# and then fails -- an error frame with no ``[DONE]``, no usage, no cost
# recorded, plus an undeserved hit to the endpoint's availability EWMA. On the
# pre-dispatch routing path it is a plain 500 with nothing delivered at all.
_DISALLOWED_SPECIAL: tuple[str, ...] = ()


def _count_with_tiktoken(text: str) -> int:
    """Count tokens for a string using tiktoken when available.

    Falls back to a token for every 4 bytes of UTF-8 while the encoding is not
    loaded. Bytes rather than characters: a CJK character is about a token,
    and 4 characters to a token would bill such text for a fraction of it.

    Args:
      text: Input string to count.

    Returns:
      Estimated token count (>= 1 for non-empty strings).
    """
    encoding = _get_tiktoken_encoding()
    if encoding is None:
        return max(1, _utf8_size(text) // 4)
    return len(encoding.encode(text, disallowed_special=_DISALLOWED_SPECIAL))


def token_limit(value: Any) -> int:
    """A configured token count, or one a client asked for, as a non-negative int (0: none)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def output_allowance(payload: Any, output_limit: Any, fields: Iterable[str]) -> int:
    """The output tokens a client's request asks for, within *output_limit*.

    What it asks for is the smallest of *fields* in *payload*: the output-limit
    fields its API reads (``serving.servers.concurrency.OUTPUT_LIMIT_FIELDS``),
    none for an API not known, when no field can be trusted. Any other field
    the body carries is ignored, as its API ignores it. *output_limit* is the
    most its route produces (``max_output_length``). The limit when no field
    holds a positive integer -- the request then runs with no limit of its own
    -- and 0 when neither names a count. Admission reserves this much output
    (``serving.servers.concurrency``). It reads the body the client wrote,
    before a route is picked: never bill from it. :func:`dispatched_output_cap`
    reads what was sent.
    """
    limit = token_limit(output_limit)
    asked = (
        min(filter(None, (token_limit(payload.get(field)) for field in fields)), default=0)
        if isinstance(payload, dict)
        else 0
    )
    if not asked:
        return limit
    return min(asked, limit) if limit else asked


def requested_token_count(value: Any) -> int:
    """A token count as an upstream reads it from a request it was sent; 0 for none.

    Read as leniently as an upstream's validator may read it -- an int, a float
    (rounded up) or a numeric string -- so that a limit the upstream honours is
    never taken for less than it is. 0 for anything else, and for a count that
    is not positive.
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return 0
    if isinstance(value, float) and math.isfinite(value) and value > 0:
        return math.ceil(value)
    return 0


def dispatched_output_cap(payload: Any, *fields: str, route_limit: Any) -> int:
    """The most output a request sent upstream lets the upstream generate.

    The largest of *fields* -- ``max_tokens``, and ``max_completion_tokens`` on
    an OpenAI-compatible route -- in *payload*, the body as it went upstream,
    each read by :func:`requested_token_count`. The largest, because which one
    an upstream honours when it gets both is its own affair. Without any,
    *route_limit*, the route's ``max_output_length``: the native adapters always
    send a limit, and the OpenAI-compatible one sends none only where the route
    declared no limits or the prompt leaves its window too little room for the
    route's (:func:`default_output_limit`). The upstream's own default is then
    unknown, and the route's limit is the most it says it produces. 0 when
    neither names a count.

    An adapter reports it with reasoning its stream does not show
    (``dispatch_watch.report_hidden_reasoning``): the upstream bills that
    reasoning as output, up to this much, and only the usage at the end of the
    stream counts it, so a stream cut off before then is billed at least this,
    or what the upstream can have generated in the time it ran when that is
    less (``dispatch_watch.DispatchRecord.output_floor``).
    """
    if isinstance(payload, dict):
        sent = max((requested_token_count(payload.get(field)) for field in fields), default=0)
        if sent:
            return sent
    return token_limit(route_limit)


def estimate_text_tokens(text: str) -> int:
    """Estimate token count for a plain text string.

    Uses tiktoken when available; otherwise a byte-based heuristic.

    Args:
      text: Input string to estimate.

    Returns:
      Estimated token count.
    """
    if not text:
        return 0
    return _count_with_tiktoken(text)


# Coarse per-modality fallback estimates for multimodal content blocks.
#
# Real image/audio token costs are provider-specific and arrive in the upstream
# ``usage`` payload; these constants only matter when we have to estimate
# locally (rate-limit pre-checks, RouteWise size hints, and usage fallbacks
# when a provider omits ``usage``). The critical point is to NEVER feed a
# base64 data URL / audio blob through the text tokenizer: a single inline
# image can be hundreds of kilobytes, which would otherwise be counted as tens
# of thousands of phantom text tokens and corrupt quota/cost accounting.
IMAGE_TOKEN_ESTIMATE = 85  # matches OpenAI's low-detail image base cost
AUDIO_TOKEN_ESTIMATE = 200  # coarse placeholder; precise counts come from upstream
VIDEO_TOKEN_ESTIMATE = 1000  # coarse placeholder; real cost scales with frames/fps upstream

#: The content block types that hold an image.
_IMAGE_BLOCK_TYPES = ("image_url", "image", "input_image")


def _collect_block(block: Any, texts: list[str]) -> int:
    """Collect one content block's text into *texts*; return its flat token count.

    Handles OpenAI-style structured blocks (``{"type": "text"|"image_url"|
    "input_audio", ...}``) as well as bare strings. Non-text blocks contribute
    a flat per-modality estimate rather than the size of their (often base64)
    payload.
    """
    if isinstance(block, str):
        texts.append(block)
        return 0
    if not isinstance(block, dict):
        return 0

    block_type = block.get("type")
    # Text blocks: {"type": "text", "text": ...}; some clients omit the type.
    if block_type == "text" or (block_type is None and "text" in block):
        text = block.get("text")
        if isinstance(text, str):
            texts.append(text)
        return 0
    if block_type in _IMAGE_BLOCK_TYPES:
        return IMAGE_TOKEN_ESTIMATE
    if block_type in ("input_audio", "audio"):
        return AUDIO_TOKEN_ESTIMATE
    if block_type in ("video_url", "video", "input_video"):
        return VIDEO_TOKEN_ESTIMATE

    # Unknown block: count any embedded text, but never the raw payload/blob.
    text = block.get("text")
    if isinstance(text, str):
        texts.append(text)
    return 0


def _collect_content(content: Any, texts: list[str]) -> int:
    """Collect a message ``content`` field of any shape; return its flat token count.

    ``content`` may be a plain string (OpenAI text style), a list of structured
    blocks (multimodal style), a single block mapping, or ``None``.
    """
    if content is None:
        return 0
    if isinstance(content, str):
        texts.append(content)
        return 0
    if isinstance(content, list):
        return sum(_collect_block(block, texts) for block in content)
    if isinstance(content, dict):
        return _collect_block(content, texts)
    texts.append(str(content))
    return 0


def _prompt_token_parts(messages: list[dict[str, Any]]) -> tuple[int, list[str]]:
    """Split a messages list into its flat token count and the texts to tokenize.

    The one walk behind :func:`estimate_prompt_tokens` and
    :func:`estimate_prompt_tokens_bounded`, so the two can never count a
    prompt differently: each message contributes its role and content texts
    plus a small overhead approximating protocol framing, and media blocks a
    flat per-modality estimate.
    """
    if not messages:
        return 0, []

    overhead_per_message = 4
    overhead_end = 3

    texts: list[str] = []
    fixed = 0
    for m in messages:
        texts.append(str(m.get("role", "")))
        fixed += _collect_content(m.get("content"), texts)
        fixed += overhead_per_message

    fixed += overhead_end
    return fixed, texts


def tool_and_reasoning_texts(messages: Any) -> tuple[str, ...]:
    """The text in *messages* that the prompt estimates below leave out.

    The names and arguments of tool calls, reasoning, and what the ``tool_use``,
    ``tool_result``, ``thinking``, ``document`` and ``search_result`` blocks of
    an Anthropic message hold: most of a coding agent's prompt. An upstream
    bills it as input, so an estimate that a request is charged by takes it as
    *extra_texts*. Media is never read, inside a tool result or a document
    either, so no payload is counted as text.
    """
    texts: list[str] = []
    blocks: list[Any] = []

    def add(value: Any) -> None:
        if isinstance(value, str):
            texts.append(value)
        elif value:
            with contextlib.suppress(TypeError, ValueError, RecursionError):
                # Not escaped to ASCII, which makes six characters of a Chinese one.
                texts.append(json.dumps(value, ensure_ascii=False))

    for message in messages if isinstance(messages, list) else ():
        if not isinstance(message, dict):
            continue
        add(message.get("reasoning_content") or message.get("reasoning"))
        calls = message.get("tool_calls")
        for call in calls if isinstance(calls, list) else ():
            if not isinstance(call, dict):
                continue
            for called in (call.get("function"), call.get("custom")):
                if isinstance(called, dict):
                    add(called.get("name"))
                    add(called.get("arguments"))
                    add(called.get("input"))
        content = message.get("content")
        if isinstance(content, list):
            blocks.extend(content)

    # A tool result or a document holds blocks of its own, to any depth.
    while blocks:
        block = blocks.pop()
        kind = block.get("type") if isinstance(block, dict) else None
        held = None
        if kind == "thinking":
            add(block.get("thinking"))
        elif kind == "tool_use":
            add(block.get("name"))
            add(block.get("input"))
        elif kind == "tool_result":
            held = block.get("content")
        elif kind == "search_result":
            add(block.get("title"))
            add(block.get("source"))
            held = block.get("content")
        elif kind == "document":
            add(block.get("title"))
            add(block.get("context"))
            source = block.get("source")
            if isinstance(source, dict):
                held = source.get("data" if source.get("type") == "text" else "content")
        _collect_content(held, texts)
        if isinstance(held, list):
            blocks.extend(held)
    return tuple(texts)


def estimate_prompt_tokens(messages: list[dict[str, Any]]) -> int:
    """Estimate token count for an OpenAI-style messages list.

    Each message contributes role + content tokens plus a small overhead to
    approximate protocol framing costs. This mirrors common counting approaches.

    Multimodal content (a list of text/image/audio blocks) is handled
    structurally: text blocks are tokenized while image/audio blocks add a flat
    per-modality estimate, so inline base64 payloads never inflate the count.

    Tokenizes the whole prompt, which takes tens of milliseconds for a long one;
    on the event loop prefer :func:`estimate_prompt_tokens_bounded`.

    Args:
      messages: Chat messages with ``role`` and ``content`` fields.

    Returns:
      Estimated prompt token count.
    """
    fixed, texts = _prompt_token_parts(messages)
    return fixed + sum(estimate_text_tokens(text) for text in texts)


#: How much text an estimate made on the event loop tokenizes, at most:
#: about 3 ms of tiktoken. A prompt with less text is counted exactly.
INLINE_ESTIMATE_MAX_CHARS = 32_768

#: Bytes in each window a bounded estimate tokenizes from a longer prompt.
_SAMPLE_WINDOW_BYTES = 512

#: Where a sampled estimate's evenly spaced windows begin, drawn afresh for each
#: estimate (seeded from the OS). At fixed offsets a caller could put
#: whitespace exactly where the windows land and be billed for a sliver of a
#: long prompt cut off mid-stream; at a random phase every byte is as likely to
#: be read as any other, so the sample is right on average whatever the text.
_SAMPLE_PHASE = random.Random()

#: More bytes, other than spaces and newlines, than one token covers in real
#: text. Measured with cl100k_base per 40 KB: at most 3.9 in this repository's
#: English docs, Python and TypeScript (3.2-3.4 on average), at most 3.5 in Go,
#: C, C++, Ruby, Java, C# and PHP; Chinese 2.8, JSON 2.0, base64 1.4. Unusual
#: text runs higher and still stays below: a stream of one-token words 4.35,
#: Markdown thick with rules 4.4, URL lists 4.1. Spaces and newlines are left
#: out because their runs (indentation, padded columns) cost next to nothing:
#: counted in, indented code reaches 6 bytes a token.
_FLOOR_BYTES_PER_TOKEN = 4.5


def _utf8_size(text: str) -> int:
    """The UTF-8 length of *text*, without encoding it when it is ASCII."""
    return len(text) if text.isascii() else len(text.encode("utf-8", "surrogatepass"))


def _dense_floor(texts: list[str], sizes: list[int]) -> int:
    """The fewest tokens the texts a sampled window is cut from can hold.

    Their UTF-8 bytes other than spaces and newlines, over
    :data:`_FLOOR_BYTES_PER_TOKEN`, rounded up: counted over every byte, so no
    arrangement of the text lowers it, and below the exact count of any real
    text. A text no longer than a window is left out, because a window reads it
    whole; it is often a role name such as ``assistant``, one token of nine
    bytes.
    """
    dense = sum(
        size - text.count(" ") - text.count("\n")
        for text, size in zip(texts, sizes, strict=True)
        if size > _SAMPLE_WINDOW_BYTES
    )
    return math.ceil(dense / _FLOOR_BYTES_PER_TOKEN)


def estimate_texts_tokens_bounded(texts: list[str], *, max_chars: int) -> int:
    """Estimate the summed token counts of *texts*, tokenizing about *max_chars* at most.

    Exactly ``sum(estimate_text_tokens(t) for t in texts)`` while the texts hold
    no more than *max_chars* characters. Past that, a sample: windows of
    :data:`_SAMPLE_WINDOW_BYTES` spread evenly over the texts' UTF-8 bytes, from
    a phase drawn at random for each estimate, are tokenized, each weighted by
    the share of the prompt it stands for. Bytes rather than characters, because
    tokens per byte vary far less between scripts than tokens per character (a
    CJK character is about one token, an English one about a quarter). A text no
    longer than a window that a window lands in is tokenized whole and weighted
    by its own size, so a prompt of many short messages is counted without bias;
    a window cut out of a longer text gives up the half token each cut edge
    adds. On real prompts the sample comes within a few percent of the exact
    count, and equals it on average, at a cost set by *max_chars* instead of by
    the prompt.

    The caller writes the text and is billed by this number, so the sample is
    never trusted below :func:`_dense_floor`, which no arrangement of the text
    can lower: a prompt that hid from the windows is still billed a token for
    every :data:`_FLOOR_BYTES_PER_TOKEN` bytes of it that are not spaces or
    newlines.
    """
    texts = [text for text in texts if text]
    if sum(len(text) for text in texts) <= max_chars:
        return sum(_count_with_tiktoken(text) for text in texts)

    sizes = [_utf8_size(text) for text in texts]
    total = sum(sizes)
    width = _SAMPLE_WINDOW_BYTES
    windows = max(1, max_chars // width)
    stride = total / windows
    phase = _SAMPLE_PHASE.random()
    starts = list(itertools.accumulate(sizes, initial=0))
    encoded: dict[int, bytes] = {}
    estimate = 0.0
    for window_index in range(windows):
        offset = min(int((window_index + phase) * stride), total - 1)
        index = bisect.bisect_right(starts, offset) - 1
        text, size = texts[index], sizes[index]
        if size <= width:
            estimate += _count_with_tiktoken(text) * stride / size
            continue
        begin = max(0, min(offset - starts[index] - width // 2, size - width))
        cut_edges = (begin > 0) + (begin + width < size)
        if size == len(text):  # ASCII: a byte offset is a character offset
            window = text[begin : begin + width]
        else:
            data = encoded.get(index)
            if data is None:
                data = encoded[index] = text.encode("utf-8", "surrogatepass")
            # A character split by the window's edges is dropped, not guessed.
            window = data[begin : begin + width].decode("utf-8", "ignore")
        window_size = _utf8_size(window)
        if not window_size:
            continue
        tokens = max(_count_with_tiktoken(window) - cut_edges / 2, 0.0)
        estimate += tokens * stride / window_size
    return max(round(estimate), _dense_floor(texts, sizes))


def estimate_prompt_tokens_bounded(
    messages: list[dict[str, Any]],
    *,
    max_chars: int = INLINE_ESTIMATE_MAX_CHARS,
    extra_texts: tuple[str, ...] = (),
) -> int:
    """:func:`estimate_prompt_tokens`, tokenizing at most about *max_chars* characters.

    Equal to ``estimate_prompt_tokens(messages)`` plus the estimate of each of
    *extra_texts* (serialized tool definitions, say) whenever all of that text
    fits in *max_chars*; a sampled estimate beyond it (see
    :func:`estimate_texts_tokens_bounded`). Use it wherever the prompt is
    caller-sized and the work must stay bounded: on the event loop above all.
    """
    fixed, texts = _prompt_token_parts(messages)
    texts.extend(extra_texts)
    return fixed + estimate_texts_tokens_bounded(texts, max_chars=max_chars)


#: How far the prompt estimate is trusted to fall short when the gateway picks
#: the output limit of a request that set none (:func:`default_output_limit`):
#: the estimate counts with ``cl100k_base``, the upstream with the model's own
#: tokenizer. The headroom the routing layer's context check allows too
#: (``routing.model_selection.constraints.PROMPT_ESTIMATE_HEADROOM``).
DEFAULT_OUTPUT_PROMPT_HEADROOM = 1.25
#: Tokens a chat template may add around the messages and tool definitions --
#: role markers, a default system prompt, tool-calling instructions -- beyond
#: the few a message the estimate allows.
DEFAULT_OUTPUT_TEMPLATE_TOKENS = 1_024
#: Tokens one image may take in the window. The estimate counts an image at
#: :data:`IMAGE_TOKEN_ESTIMATE`; a vision encoder sizes it by its resolution,
#: and a large image takes over ten thousand.
DEFAULT_OUTPUT_IMAGE_TOKENS = 16_384


def _prompt_bound(messages: list[dict[str, Any]], tools: Any) -> int | None:
    """The most tokens the prompt may take upstream; None when that cannot be told.

    The bounded estimate of its text -- the messages' content, the tool calls
    and reasoning they carry, and the tool definitions -- times
    :data:`DEFAULT_OUTPUT_PROMPT_HEADROOM`, plus
    :data:`DEFAULT_OUTPUT_TEMPLATE_TOKENS`, plus
    :data:`DEFAULT_OUTPUT_IMAGE_TOKENS` for each image. None for a prompt with
    audio, video or any other block whose size depends on what the gateway does
    not read.
    """
    images = 0
    extra_texts: list[str] = [json.dumps(tools)] if tools else []
    for message in messages:
        content = message.get("content")
        blocks = content if isinstance(content, list) else [content]
        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text" or (block_type is None and "text" in block):
                continue
            if block_type not in _IMAGE_BLOCK_TYPES:
                return None
            images += 1
        tool_calls = message.get("tool_calls")
        if tool_calls:
            extra_texts.append(json.dumps(tool_calls))
        for key in ("reasoning_content", "reasoning"):
            reasoning = message.get(key)
            if isinstance(reasoning, str) and reasoning:
                extra_texts.append(reasoning)
    estimate = estimate_prompt_tokens_bounded(messages, extra_texts=tuple(extra_texts))
    return (
        math.ceil(estimate * DEFAULT_OUTPUT_PROMPT_HEADROOM)
        + DEFAULT_OUTPUT_TEMPLATE_TOKENS
        + images * DEFAULT_OUTPUT_IMAGE_TOKENS
    )


def default_output_limit(
    messages: list[dict[str, Any]],
    *,
    tools: Any = None,
    context_length: Any,
    max_output_length: Any,
) -> int:
    """The output limit to send with a chat request that set none; 0 to send none.

    *max_output_length*, the route's, when the prompt leaves room for all of it
    in *context_length*, the route's window. An OpenAI-compatible engine (vLLM,
    SGLang) refuses a request whose prompt and ``max_tokens`` together exceed
    its window, and without ``max_tokens`` generates until the window is full:
    so the limit is sent only where it cannot turn a request the engine takes
    into one it refuses. The prompt is sized from above (:func:`_prompt_bound`).

    0 for a prompt too long for the whole limit, rather than a smaller one: the
    upstream then stops where the window ends, at most about the limit plus the
    margin the prompt was sized with, whereas a smaller limit computed from an
    estimate could still be refused, or cut short an answer the window has room
    for. 0 as well for a prompt whose size cannot be told, and when either
    count is unknown or 0, as an embedding model's output limit is; and while
    the encoding is not loaded, since the heuristic can count less than the
    engine does by more than the headroom allows. Never raises.
    """
    limit = token_limit(max_output_length)
    window = token_limit(context_length)
    if not limit or not window or _get_tiktoken_encoding() is None:
        return 0
    try:
        prompt = _prompt_bound(messages, tools)
    except Exception:
        # A body this cannot read is sent as it was before: without a limit.
        return 0
    if prompt is None or prompt + limit > window:
        return 0
    return limit


#: One small pool for tokenizing off the event loop. tiktoken releases the GIL
#: while it encodes, so the loop keeps serving meanwhile; a pool of its own
#: keeps a burst of token counting from queueing ahead of other work handed to
#: the default executor, and bounds how much of it runs at once.
_TOKENIZER_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="tokenizer"
)


async def run_tokenization(func: Callable[..., T], *args: Any) -> T:
    """Run ``func(*args)`` in the tokenizer pool and return its result.

    *args* must not be mutated by anyone else while it runs. A cancelled call
    that has not started is dropped from the pool; one that has started runs to
    completion, which the callers bound by bounding the text.
    """
    loop = asyncio.get_running_loop()
    # The caller's context goes along, as with ``asyncio.to_thread``, so log
    # lines from the worker still carry the request they belong to.
    context = contextvars.copy_context()
    return await loop.run_in_executor(_TOKENIZER_POOL, functools.partial(context.run, func, *args))


__all__ = [
    "INLINE_ESTIMATE_MAX_CHARS",
    "estimate_prompt_tokens",
    "estimate_prompt_tokens_bounded",
    "estimate_text_tokens",
    "estimate_texts_tokens_bounded",
    "run_tokenization",
    "start_encoding_loader",
    "stop_encoding_loader",
    "tool_and_reasoning_texts",
]
