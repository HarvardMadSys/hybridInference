"""In-flight prefill accounting so routing can steer around busy endpoints.

Weighted-random selection balances *request counts*, which is the wrong unit
for a prefill-bound deployment. One 700k-token cache-miss prompt occupies a
replica for minutes while a 500-token prompt costs milliseconds, yet both count
as "one request". The result is head-of-line blocking: small interactive
requests queue behind a mega-prefill on the replica that happens to be holding
it, while sibling replicas sit idle.

What is tracked is *un-cached* prefill. Charging full prompt size would be
actively harmful: the fleet runs above 90% prefix-cache hit, so a warm 500k
continuation would report its endpoint as blocked when it is really about to
prefill a few thousand delta tokens, and every diversion that followed would
land on a cold endpoint and manufacture a real cache miss. The cached prefix is
estimated from the caller's last *completed* prompt on that endpoint -- agentic prompts
grow monotonically, so the growth is the un-cached part -- which costs one dict
lookup rather than the tokenization a true prefix match would need.

This module tracks, per endpoint, how many un-cached prompt tokens are currently
in prefill, and exposes that as a selection signal:

- :func:`estimate_prefill_tokens` -- a deliberately cheap prompt-size estimate.
- :class:`PrefillLoadTracker` -- in-flight token accounting per endpoint, plus
  the "elephant" (very large prefill) counters used for isolation.
- :meth:`PrefillLoadTracker.select_index` -- power-of-two-choices selection that
  keeps configured weights meaningful while avoiding the hot endpoint.

The tracker measures *prefill*, not whole requests: a lease is released once the
first token arrives, because at that point the prompt is resident and the
endpoint is decoding rather than prefilling. Holding the lease for the whole
stream would let a long, cheap decode masquerade as prefill pressure.

Nor is a request prefilling before it reaches the endpoint. A lease is taken
when selection commits, so that concurrent selections see it and spread, but it
counts against other callers' affinity ceiling only once its request has left
the gateway (:meth:`PrefillLoadTracker.mark_dispatched`). A request can wait
here for up to half a minute -- fetching remote media, queued for an outbound
slot -- and counted from selection, one large prompt stalled that way moved
every caller pinned to its endpoint onto a cold one, without ever reaching an
engine. No lease charges more than its route's context window either: that is
the most one endpoint can be made to prefill for one request.

Accounting only: this module never blocks, rejects, or queues a request. The
worst it does is prefer a different endpoint that is already admissible.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from serving.config.app_config import config_value, on_change
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

logger = get_logger(__name__)


def _env_int(name: str, default: int) -> int:
    """Read a non-negative int setting, falling back on bad input.

    Args:
        name: Setting (environment variable) name, resolved through
            ``config_value``: the database-backed value, then the environment.
        default: Value to use when unset, unparseable, or negative.

    Returns:
        The configured integer, or ``default``.
    """
    raw = config_value(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("invalid %s=%r; using %d", name, raw, default)
        return default
    if value < 0:
        logger.warning("negative %s=%d; using %d", name, value, default)
        return default
    return value


# The knobs below are module constants on the routing path, re-read from the
# configuration at import and after every change (_load_settings), so a change
# applies to the next routing decision.

# Default-on with a kill switch, matching ROUTING_AFFINITY_ENABLED.
PREFILL_AWARE_ENABLED: bool = True

# A prompt at or above this many estimated tokens is an "elephant": large enough
# that its prefill alone can stall an endpoint for other callers. 200k is drawn
# from the production distribution, where p95 prompt size sits far below it and
# the requests that caused multi-minute TTFT sat well above.
ELEPHANT_TOKENS: int = 200_000

# How many elephants one endpoint may prefill concurrently. Two stacked
# mega-prefills are what turns a slow request into a timed-out one, so the
# default keeps them serialized across replicas rather than piled onto one.
ELEPHANT_LIMIT: int = 1

# Backlog at which the load tie-break starts overriding a weighted draw. Below
# this an endpoint is merely busy, not blocked, and route weights (which encode
# cost and provider preference, not just capacity) should keep deciding. Sized
# well above an ordinary prompt so normal traffic never trips it.
INTERVENE_TOKENS: int = 50_000

# Estimated un-cached prefill an endpoint must save for selection to prefer it
# over the weighted draw's choice. A prefix-cache hit is the single largest
# latency term a request can avoid, but route weights encode cost and
# contractual preference, and a difference smaller than this is jitter or a
# partly-shared prefix -- not the conversation's own warm head. Below the
# threshold the configured weight keeps deciding, exactly as it did before
# locality was considered.
LOCALITY_MIN_SAVING_TOKENS: int = 4_096

# Whether locality may move a request at all.
#
# Locality has its own switch because it changes routing on every
# FixedRouter request, and the only other way to turn it off --
# ``ROUTING_PREFILL_AWARE_ENABLED=0`` -- gives up all prefill-aware
# routing with it.
LOCALITY_ENABLED: bool = True

# Minimum symmetric weight ratio between the drawn and warmer candidate before
# locality may move the request.
#
# The saving threshold says *how much* prefill a move must avoid; this says how
# strong a preference it may overturn. Weights are not only a load split: for a
# remote provider they encode cost, and for an operator they encode a deliberate
# choice, so a cache hit -- which saves one prefill -- must not silently turn
# weighted routing into "always the warmest endpoint". At half, a 60/40 pair may
# follow the prefix in either direction, while 90/10 stays on the 90 in both
# directions and a first turn with no prefix at all is unaffected. Both weights
# must be positive; an unweighted pool is unaffected.
LOCALITY_MIN_WEIGHT_SHARE: float = 0.5

# Longest a conversation may stay on one endpoint under locality.
#
# Each completed turn writes a fresh warm-prefix hint with a new expiry, so
# the hint's own age never lapses while a conversation is active: locality
# would otherwise hold a conversation on one endpoint for ever. The affinity
# pin carries the same cap for the same reason -- a reweight or a recovery
# from a failover must reach a busy caller. This is that cap, measured from
# the time the conversation first landed on the endpoint, across the hint's
# refreshes.
LOCALITY_MAX_AGE_SEC: float = 24 * 60 * 60

# Session affinity is a cache-locality optimization, not a correctness
# guarantee. Above this in-flight backlog the pin costs more (queueing behind a
# mega-prefill) than the prefix-cache hit it buys, so selection is re-run.
AFFINITY_BACKLOG_CEILING: int = 150_000

# Scheduling priority stamped on requests to endpoints that run sglang priority
# scheduling. sglang schedules the *higher* integer first and preempts a running
# request only once the gap reaches its --priority-scheduling-preemption-threshold
# (default 10), so the spacing between these three values *is* the policy:
#
#   interactive - elephant = 20  >= 10  -> an arriving small prompt can retract a
#                                          mega-prefill that already holds the GPU
#   interactive - large     =  5  <  10  -> ordinary prompts only queue ahead of a
#                                          large one, never preempt it
#   interactive - interactive = 0        -> peers never preempt each other, so
#                                          normal traffic sees no retraction churn
#
# Retraction is not free even though the radix cache keeps the prefix, which is
# why only the elephant tier is exposed to it: it is the one tier whose prefill
# is long enough that waiting it out is worse than restarting it.
PRIORITY_INTERACTIVE: int = 20
PRIORITY_LARGE: int = 15
PRIORITY_ELEPHANT: int = 0

# Bounds on the per-(caller, endpoint) prompt-size memory used to discount a
# warm continuation.
#
# The TTL is the shortest interval after which the prefix it describes can be
# gone: the local proxy stops an idle backend after 24 minutes
# (ops/local_deployment_proxy, IDLE_TIMEOUT=1440s), which empties the radix
# cache entirely. A hint that outlives that is evidence for a cache nobody
# holds -- and since this now selects a preemption-capable priority tier, the
# cost of believing it is a cold mega-prefill stamped interactive, retracting
# work that was correctly tiered. Twenty minutes keeps it strictly inside the
# window in which the backend that wrote it is still up.
#
# A restart *within* that window is what `forget_endpoint` covers.
#
# Configurable because the 24-minute figure is the shipped default, not a
# guarantee: a deployment that lowers IDLE_TIMEOUT, or a backend whose radix
# cache evicts under memory pressure, can drop a prefix sooner. Lower this to
# match. No setting makes the hint a promise -- only the backend knows what it
# still holds -- so the value is chosen to fail in the direction that forgoes a
# discount rather than the one that grants a preemption.
_PREFIX_HINT_TTL_SEC: float = float(20 * 60)
_PREFIX_HINT_MAX_ENTRIES: int = 50_000


def _load_settings() -> None:
    """Read the ``ROUTING_PREFILL_*`` and ``ROUTING_PRIORITY_*`` settings."""
    global PREFILL_AWARE_ENABLED, ELEPHANT_TOKENS, ELEPHANT_LIMIT, INTERVENE_TOKENS
    global AFFINITY_BACKLOG_CEILING, PRIORITY_INTERACTIVE, PRIORITY_LARGE, PRIORITY_ELEPHANT
    global LOCALITY_ENABLED, LOCALITY_MAX_AGE_SEC
    global _PREFIX_HINT_TTL_SEC
    PREFILL_AWARE_ENABLED = config_value("ROUTING_PREFILL_AWARE_ENABLED", "1") != "0"
    ELEPHANT_TOKENS = _env_int("ROUTING_PREFILL_ELEPHANT_TOKENS", 200_000)
    ELEPHANT_LIMIT = _env_int("ROUTING_PREFILL_ELEPHANT_LIMIT", 1)
    INTERVENE_TOKENS = _env_int("ROUTING_PREFILL_INTERVENE_TOKENS", 50_000)
    AFFINITY_BACKLOG_CEILING = _env_int("ROUTING_PREFILL_AFFINITY_CEILING", 150_000)
    PRIORITY_INTERACTIVE = _env_int("ROUTING_PRIORITY_INTERACTIVE", 20)
    PRIORITY_LARGE = _env_int("ROUTING_PRIORITY_LARGE", 15)
    PRIORITY_ELEPHANT = _env_int("ROUTING_PRIORITY_ELEPHANT", 0)
    _PREFIX_HINT_TTL_SEC = float(_env_int("ROUTING_PREFILL_HINT_TTL_SEC", 20 * 60))
    LOCALITY_ENABLED = config_value("ROUTING_PREFILL_LOCALITY_ENABLED", "1") != "0"
    LOCALITY_MAX_AGE_SEC = float(_env_int("ROUTING_PREFILL_LOCALITY_MAX_AGE_SEC", 24 * 60 * 60))


_load_settings()
on_change(_load_settings)

# Bytes per token for the cheap estimator. Deliberately coarse -- see
# estimate_prefill_tokens for why precision is not worth the CPU here -- but
# measured in UTF-8 bytes rather than characters, because the two diverge by
# more than the tolerance this feeds. A CJK character is one token and three
# bytes; at four *characters* per token a 100k-token Chinese prompt estimates
# at 25k and lands in the interactive tier, which is the one tier allowed to
# preempt. Bytes put it at ~75k instead: still approximate, no longer
# approximate in the direction that hands a mega-prefill the preempting tier.
_BYTES_PER_TOKEN: int = 4

# Flat costs for non-text blocks, mirroring serving.utils.tokens so a base64
# image is never char-counted as a colossal text prompt.
_IMAGE_TOKENS: int = 85
_AUDIO_TOKENS: int = 200

# How much of each message identifies the conversation it belongs to, and how
# many messages deep to look for the opening turn. A per-message budget rather
# than one budget over the whole head: a coding agent's system prompt runs well
# past any single-slice bound, and a shared system prompt that swallowed the
# budget would fingerprint every one of that agent's conversations identically
# -- which is the collision this exists to prevent.
_FINGERPRINT_CHARS_PER_MESSAGE: int = 2048
_FINGERPRINT_MAX_MESSAGES: int = 4


def _text_size(text: str) -> int:
    """Return a text's UTF-8 byte length, without paying for it on ASCII.

    ``isascii()`` is a C-level scan with no allocation and is true for the bulk
    of this fleet's traffic, where the byte length is the character length. Only
    text that is actually multibyte pays for an encode.
    """
    return len(text) if text.isascii() else len(text.encode("utf-8", "ignore"))


def _content_chars(content: Any) -> int:
    """Return an approximate character count for one message's content.

    Args:
        content: A message ``content`` field: a string, a list of multimodal
            blocks, or None.

    Returns:
        Character count for text, with flat per-modality substitutes (scaled to
        chars) for image/audio blocks.
    """
    if content is None:
        return 0
    if isinstance(content, str):
        return _text_size(content)
    if isinstance(content, list):
        total = 0
        for block in content:
            if isinstance(block, str):
                total += _text_size(block)
                continue
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in ("image", "image_url"):
                total += _IMAGE_TOKENS * _BYTES_PER_TOKEN
            elif btype in ("audio", "input_audio"):
                total += _AUDIO_TOKENS * _BYTES_PER_TOKEN
            else:
                text = block.get("text")
                if not isinstance(text, str):
                    # Anthropic's tool_use.input and tool_result.content carry no
                    # "text" field, and on an agent surface they are most of the
                    # prompt -- file contents going out, command output coming
                    # back. Counting only text blocks would price a tool-heavy
                    # Claude Code history at nearly nothing.
                    total += _serialized_chars(block)
                elif isinstance(text, str):
                    total += _text_size(text)
        return total
    return len(str(content))


def estimate_prefill_tokens(
    messages: Sequence[dict[str, Any]] | None,
    *,
    tools: Any = None,
    response_format: Any = None,
) -> int:
    """Estimate prompt size in tokens, cheaply enough for the routing hot path.

    Uses a byte heuristic rather than ``serving.utils.tokens``: real
    tokenization of a 700k-token prompt means pushing megabytes of text through
    tiktoken on every request, and this value only has to be good enough to rank
    endpoints and recognize an elephant. Being off by 20% changes nothing about
    which endpoint wins; spending 100ms of CPU to route would.

    Everything the adapter forwards counts, not just ``content``. Tool
    definitions and a structured-output schema are serialized into the same
    upstream body, and inside each message ``_clean_message`` preserves every
    non-None field -- so an assistant turn carrying ``tool_calls`` with large
    ``arguments``, or ``reasoning_content``, is prompt-bearing even when its
    ``content`` is null. An agentic history of tool calls, or a large MCP
    catalog, therefore imposes far more prefill than its visible turn suggests,
    and sizing on message content alone would rank it as though it had not.

    Args:
        messages: OpenAI-style messages, or None.
        tools: Tool definitions from the request, if any.
        response_format: Structured-output spec from the request, if any.

    Returns:
        Estimated prompt tokens (never negative).
    """
    chars = 0
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        chars += _content_chars(message.get("content")) + _message_extra_chars(message)
    chars += _serialized_chars(tools) + _serialized_chars(response_format)
    return chars // _BYTES_PER_TOKEN


def _media_identity(block: dict[str, Any]) -> str:
    """Return a cheap, stable identity for one image/audio block.

    The payload is digested rather than sampled. Edges-and-length was cheaper,
    but it is a spot check by another name: swapping bytes in the middle of an
    equally sized attachment left the identity unchanged while the upstream
    prefix was invalid from that attachment onward -- the same hole the anchor
    closed for text, and closing it there while leaving it open here would just
    move the entry point.

    A digest is one pass with no copy, which is the same order as the size walk
    this module already does over every prompt; what it must never do is *keep*
    the payload, so a megabyte data URL is hashed and discarded rather than
    concatenated into an evidence string.
    """
    kind = block.get("type") or "media"
    payload = block.get("image_url") or block.get("input_audio") or block.get("source") or ""
    if isinstance(payload, dict):
        payload = payload.get("url") or payload.get("data") or ""
    if not isinstance(payload, str):
        payload = str(payload)
    digest = hashlib.blake2b(payload.encode("utf-8", "ignore"), digest_size=8).hexdigest()
    return f"\x03{kind}:{len(payload)}:{digest}"


def _prefix_units(messages: Sequence[dict[str, Any]] | None) -> Iterator[str]:
    """Yield the prompt's prefix-bearing content, in the order the upstream sees it.

    One canonical stream per prompt, so two identical prompts produce identical
    units and a changed one diverges at the point it changed. Text is yielded
    verbatim; media contributes :func:`_media_identity` rather than its payload;
    every non-content field a message carries (tool calls, reasoning) is
    serialized in its own key order. Role markers separate messages so a
    boundary cannot be forged by concatenating two prompts' text.

    Deliberately not ``sort_keys``: ``_clean_message`` forwards a message with
    its keys in the order the client sent them, so two orderings are two
    different request bodies and two different cached prefixes. Normalizing them
    to one identity would vouch for a prefix that changed -- the unsafe
    direction. Keeping the order costs at worst a discount forgone when a client
    reshuffles its own JSON, which is the safe one.
    """
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        yield f"\x01{message.get('role')}\x02"
        content = message.get("content")
        if isinstance(content, str):
            yield content
        elif isinstance(content, list):
            for block in content:
                # A block marker, so re-splitting the same characters across
                # blocks is a different prompt here as well as upstream: the
                # adapter joins text blocks with a newline, so ["ab"] and
                # ["a", "b"] serialize differently and cache differently.
                yield "\x04"
                if isinstance(block, str):
                    yield block
                elif isinstance(block, dict):
                    if block.get("type") in ("image", "image_url", "audio", "input_audio"):
                        yield _media_identity(block)
                    else:
                        text = block.get("text")
                        if isinstance(text, str):
                            yield text
                        else:
                            # tool_use / tool_result / thinking blocks: serialized
                            # rather than skipped, so editing tool history cannot
                            # validate as an unchanged prefix.
                            with contextlib.suppress(TypeError, ValueError):
                                yield json.dumps(block)
        extra = {k: v for k, v in message.items() if k not in ("role", "content") and v is not None}
        if extra:
            with contextlib.suppress(TypeError, ValueError):
                yield json.dumps(extra)


def prompt_anchor(messages: Sequence[dict[str, Any]] | None) -> tuple[int, str] | None:
    """Return (prefix length, digest of the whole prefix) for a prompt.

    Stored with the prefix hint and re-checked on the next turn, where it proves
    that the later prompt *contains this one as a prefix* -- not merely that the
    two share an opening, and not merely that they agree at one sampled window.
    A spot check can be satisfied by a prompt that matches at the sample and
    differs in between; a prefix digest cannot.

    This is what makes the discount evidence-based rather than assumed. The
    conversation fingerprint says "the same conversation started here"; the
    anchor says "and every character we measured is still here, unchanged".

    Hashed incrementally over :func:`_prefix_units` so a megabyte-scale prompt
    costs one pass and no copy of itself.

    Returns:
        The pair, or None for a prompt with nothing to anchor on.
    """
    digest = hashlib.blake2b(digest_size=8)
    length = 0
    for unit in _prefix_units(messages):
        digest.update(unit.encode("utf-8", "ignore"))
        length += len(unit)
    if length == 0:
        return None
    return length, digest.hexdigest()


def _anchor_holds(messages: Sequence[dict[str, Any]] | None, anchor: tuple[int, str]) -> bool:
    """Return True when the remembered prompt is a prefix of this one."""
    length, expected = anchor
    if length <= 0:
        return False
    digest = hashlib.blake2b(digest_size=8)
    seen = 0
    for unit in _prefix_units(messages):
        if seen >= length:
            break
        take = unit[: length - seen]
        digest.update(take.encode("utf-8", "ignore"))
        seen += len(take)
    # Short of the remembered length: cannot contain it, let alone extend it.
    return seen == length and digest.hexdigest() == expected


def _message_extra_chars(message: dict[str, Any]) -> int:
    """Return the char cost of a message's non-content fields.

    ``role`` is a word and ``content`` is counted separately by the caller;
    everything else the adapter preserves -- ``tool_calls`` and their serialized
    ``arguments``, ``reasoning_content``, ``name``, ``tool_call_id`` -- is prompt
    text the upstream prefills like any other.
    """
    extra = {k: v for k, v in message.items() if k not in ("role", "content") and v is not None}
    return _serialized_chars(extra)


def _serialized_chars(value: Any) -> int:
    """Return the char cost of a non-message prompt field (tools, schemas).

    These reach the upstream as JSON, so their serialized length is what the
    model prefills. Sized with ``json.dumps`` rather than walked structurally
    because the shape is arbitrary and the objects are small next to the prompts
    this module exists to measure; anything unserializable is skipped rather
    than guessed at.
    """
    if not value:
        return 0
    try:
        # ensure_ascii escapes multibyte text to \uXXXX, which over-counts rather
        # than under-counts it -- the safe direction for a tier that preempts.
        return len(json.dumps(value))
    except (TypeError, ValueError):
        return 0


def _content_text(content: Any, limit: int) -> str:
    """Return up to ``limit`` chars of a message's text, ignoring binary blocks.

    Only text identifies a conversation here: image and audio blocks are skipped
    rather than summarized, because a base64 payload would dominate the slice
    and two different prompts carrying the same attachment would collide.
    """
    if limit <= 0:
        return ""
    if isinstance(content, str):
        return content[:limit]
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    remaining = limit
    for block in content:
        if remaining <= 0:
            break
        text = ""
        if isinstance(block, str):
            text = block
        elif isinstance(block, dict) and block.get("type") not in (
            "image",
            "image_url",
            "audio",
            "input_audio",
        ):
            value = block.get("text")
            text = value if isinstance(value, str) else ""
        if not text:
            continue
        parts.append("\x04" + text[:remaining])
        remaining -= len(parts[-1])
    return "".join(parts)


def conversation_fingerprint(
    messages: Sequence[dict[str, Any]] | None,
    *,
    tools: Any = None,
    response_format: Any = None,
) -> str | None:
    """Identify *which* conversation a prompt belongs to, cheaply.

    The warm-continuation discount keys on the caller, and a caller is not a
    conversation: one API key, grant, or NAT'd IP sends many. Without an
    identity, a caller who follows a 500k-token conversation with an unrelated
    500k-token one has the second discounted to nothing -- harmless as a routing
    hint, but as a *priority* it hands a genuinely cold mega-prefill the
    interactive tier, letting it jump the queue and retract a real elephant.

    What identifies a conversation is its *opening*: the leading system messages
    plus the first user turn. Both are fixed for the life of an append-only
    conversation -- later turns are appended after them -- so a continuation
    hashes identically from turn two onwards, while a different conversation
    from the same caller differs in its first user message and does not.

    Each message contributes at most ``_FINGERPRINT_CHARS_PER_MESSAGE``, and at
    most ``_FINGERPRINT_MAX_MESSAGES`` are read. The per-message budget is the
    load-bearing part: one budget spread over the head would be swallowed whole
    by a coding agent's system prompt, which runs to tens of KB, and every
    conversation that agent ever sends would then fingerprint the same -- the
    exact collision this exists to prevent. Roles are hashed alongside the text
    so a message boundary cannot be forged by concatenation.

    Two conversations that share both a system prompt *and* a first user turn
    still collide, and that is the intended limit: they share a genuine prefix
    of that length, which really is resident in the endpoint's radix cache.

    Tool definitions and the output schema are part of the identity too, because
    they are part of the *prefix*: the chat template renders them ahead of the
    conversation, so swapping one tool catalog for another of the same size
    invalidates the cache from that point while leaving both the messages and
    the token total unchanged. Hashed whole rather than sliced, and in the
    client's own key order rather than sorted -- a change anywhere in them,
    ordering included, breaks the prefix, so it must break the digest.

    Args:
        messages: OpenAI-style messages, or None.
        tools: Tool definitions from the request, if any.
        response_format: Structured-output spec from the request, if any.

    Returns:
        A short hex digest, or None when there is nothing to fingerprint (a
        pure-image first turn with no tools), which callers must read as "cannot
        vouch for this" rather than as a match.
    """
    head: list[str] = []
    for label, value in (("tools", tools), ("schema", response_format)):
        # Unserializable: contributes nothing rather than a fake identity.
        with contextlib.suppress(TypeError, ValueError):
            if value:
                head.append(f"{label}:{json.dumps(value)}")
    seen_user = False
    for message in (messages or ())[:_FINGERPRINT_MAX_MESSAGES]:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        text = _content_text(message.get("content"), _FINGERPRINT_CHARS_PER_MESSAGE)
        if text:
            head.append(f"{role}:{text}")
        # The first user turn is the discriminator; nothing after it adds
        # identity, and reading further would make the digest move as the
        # conversation grows.
        if role == "user":
            seen_user = True
        if seen_user:
            break
    if not head:
        return None
    return hashlib.blake2b("\x00".join(head).encode("utf-8", "ignore"), digest_size=8).hexdigest()


def priority_for_prefill(tokens: int) -> int:
    """Map an estimated prompt size to an upstream scheduling priority.

    The gateway is the only authority on this value -- a client-supplied
    ``priority`` never reaches an upstream, because the adapters forward a
    whitelist of sampling params and this is not one of them. Which is the
    point: priority is a claim about the *cost* a request imposes on the shared
    replica, and no caller is disinterested about its own.

    The tiers reuse the thresholds selection already runs on, so one prompt is
    never an elephant for routing and an ordinary request for scheduling:

    - at or above :data:`ELEPHANT_TOKENS` -- a prefill long enough to stall the
      replica for everyone else; scheduled last and preemptible.
    - at or above :data:`INTERVENE_TOKENS` -- large enough to matter, not large
      enough to be worth retracting once it has started.
    - below both -- interactive traffic, which is what this exists to protect.

    Size is the only input on purpose. Deriving it from the caller (paying tier,
    API key) would make it a fairness lever rather than a scheduling one, and the
    request that suffers most from a mega-prefill is usually another caller's.

    Args:
        tokens: Estimated un-cached prompt tokens, from
            :func:`estimate_prefill_tokens`.

    Returns:
        The priority integer to stamp on the upstream request body.
    """
    if tokens >= ELEPHANT_TOKENS:
        return PRIORITY_ELEPHANT
    if tokens >= INTERVENE_TOKENS:
        return PRIORITY_LARGE
    return PRIORITY_INTERACTIVE


@dataclass(frozen=True)
class _PrefixHint:
    """One caller's last prompt on one endpoint, for warm-continuation discounting.

    Attributes:
        tokens: That prompt's estimated total size.
        expires_at: Clock value past which the radix cache is assumed cold.
        fingerprint: Which conversation it was, or None when it could not be
            fingerprinted. Consulted only by callers that pass one, so routing
            keeps the caller-scoped discount it was built with while scheduling
            priority -- where a wrong discount preempts real work rather than
            merely skewing a load estimate -- requires the match.
        anchor: That prompt's length and tail digest, so a later turn can be
            shown to *contain* it rather than merely to share its opening.
    """

    tokens: int
    expires_at: float
    fingerprint: str | None = None
    anchor: tuple[int, str] | None = None
    #: When this conversation first landed on this endpoint, preserved across
    #: the hint's own refreshes. Each completed turn writes a fresh hint with a
    #: new expiry, so the hint's age never lapses on its own; this is what the
    #: locality age cap reads, so a conversation cannot stay pinned here for
    #: ever by sending another turn.
    first_seen_at: float = 0.0


@dataclass
class PrefillLease:
    """A claim on one endpoint's prefill budget, released once prefill ends.

    Attributes:
        endpoint_id: Endpoint the tokens were charged to.
        tokens: Estimated *un-cached* prefill tokens charged.
        elephant: Whether this lease counted against the elephant limit.
        affinity_key: Caller this load belongs to, so a caller's own in-flight
            work can be excluded when testing its affinity ceiling.
        released: Set once the lease has been returned; makes release idempotent
            so the streaming path can release on first token and again in a
            ``finally`` without double-crediting.
        prompt_tokens: This request's estimated *total* prompt size, written to
            the prefix hint only once prefill is confirmed complete.
        fingerprint: Which conversation the prompt belongs to, stored with that
            hint so a later turn can prove it is the same one.
        anchor: This prompt's length and tail digest, stored with that hint so a
            later turn can prove it contains this one.
        dispatched: Whether the request has left the gateway, so that its
            tokens count against other callers' affinity ceiling
            (:meth:`PrefillLoadTracker.should_keep_affinity`). Changed only
            through :meth:`PrefillLoadTracker.mark_dispatched`.
    """

    endpoint_id: str
    tokens: int
    elephant: bool
    affinity_key: str | None = None
    released: bool = False
    prompt_tokens: int = 0
    fingerprint: str | None = None
    anchor: tuple[int, str] | None = None
    dispatched: bool = False


class PrefillLoadTracker:
    """Per-endpoint in-flight prefill accounting and load-aware selection.

    Thread safety: ``_lock`` protects the accounting maps, while
    ``_routing_lock`` serializes a route's load snapshot and lease reservation
    across routers that share this tracker. Routing transactions contain only
    synchronous local work; no upstream I/O or await is allowed inside them.

    What is counted is *un-cached* prefill, not prompt size. Nearly all large
    prompts here are warm continuations -- the production fleet runs above 90%
    prefix-cache hit -- so charging full prompt length would report an endpoint
    as blocked when it is about to prefill a few thousand delta tokens, and the
    diversions that followed would each land on a cold endpoint and manufacture
    the very cache misses this exists to prevent.

    Args:
        elephant_tokens: Un-cached prefill at which a request counts as an
            elephant. ``None`` follows ``ROUTING_PREFILL_ELEPHANT_TOKENS``.
        elephant_limit: Concurrent elephants permitted per endpoint. ``None``
            follows ``ROUTING_PREFILL_ELEPHANT_LIMIT``.
        clock: Monotonic time source, injectable for tests.
    """

    def __init__(
        self,
        *,
        elephant_tokens: int | None = None,
        elephant_limit: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # The state lock protects the accounting maps.  A separate RLock
        # serializes route snapshots and reservations without keeping the
        # accounting lock held through expensive candidate computation.
        self._lock = threading.RLock()
        self._routing_lock = threading.RLock()
        # Every live lease, from selection on: what selection spreads over.
        self._backlog: dict[str, int] = {}
        self._elephants: dict[str, int] = {}
        # The live leases whose request has left the gateway: what the affinity
        # ceiling compares (see ``mark_dispatched``).
        self._dispatched: dict[str, int] = {}
        # The share of ``_dispatched`` attributed to one caller on one endpoint,
        # so a caller's own work never counts against its own affinity ceiling.
        self._by_caller: dict[tuple[str, str], int] = {}
        # (affinity_key, endpoint_id) -> (last prompt tokens, expiry).
        self._prefix_hints: OrderedDict[tuple[str, str], _PrefixHint] = OrderedDict()
        # endpoint_id -> the affinity keys holding a hint on it: the same keys as
        # ``_prefix_hints``, indexed so that forgetting one endpoint costs the
        # hints it holds rather than a scan of every caller's.
        self._hint_callers: dict[str, set[str]] = {}
        self._fixed_elephant_tokens = elephant_tokens
        self._fixed_elephant_limit = elephant_limit
        self._clock = clock

    @contextlib.contextmanager
    def routing_transaction(self) -> Iterator[None]:
        """Serialize a route's load snapshot and lease reservation.

        Route selection must observe the same load state that its primary
        reservation updates.  Callers should hold this context only around
        local candidate construction/selection and lease acquisition; it must
        not span an upstream request. Lease releases may run outside this
        transaction: the accounting lock keeps those mutations coherent, and
        a concurrent release only reduces the outstanding load snapshot.
        """
        with self._routing_lock:
            yield

    def uncached_estimate(
        self,
        endpoint_id: str,
        tokens: int,
        affinity_key: str | None = None,
        *,
        fingerprint: str | None = None,
        messages: Sequence[dict[str, Any]] | None = None,
    ) -> int:
        """Estimate what this endpoint must actually prefill for this prompt.

        Agentic prompts grow monotonically: turn N+1 is turn N plus a tool
        result. So for a caller that already sent a prompt to this endpoint,
        the un-cached remainder is roughly the growth since then, and the rest
        is resident in the endpoint's radix cache. A caller with no history on
        the endpoint gets charged in full, which is correct -- that is exactly
        the cold prefill that blocks a replica, and it makes moving a warm
        session look as expensive as it really is.

        Deliberately a remembered integer rather than block hashing: this runs
        on the routing path, and the tokenization a real prefix match needs is
        the cost this whole module is written to avoid.

        Two optional checks tighten this for callers that cannot afford a wrong
        answer. ``fingerprint`` requires the remembered turn to belong to the
        same conversation; ``messages`` additionally requires this prompt to
        *contain* the remembered one, verified against its stored anchor. A fork
        or retry sharing only the opening passes the first and fails the second,
        which is the difference between subtracting a cached prefix and
        subtracting one that diverged.

        Args:
            endpoint_id: Candidate endpoint.
            tokens: Estimated total prompt tokens.
            affinity_key: Caller identity, or None when unknown.
            fingerprint: Conversation identity to require a match on.
            messages: This request's messages, to verify the stored anchor.

        Returns:
            Estimated un-cached prefill tokens, never negative.
        """
        total = max(int(tokens), 0)
        if affinity_key is None:
            return total
        with self._lock:
            hint = self._prefix_hints.get((affinity_key, endpoint_id))
            if hint is None or hint.expires_at <= self._clock():
                return total
            if fingerprint is not None and fingerprint != hint.fingerprint:
                return total
            remembered_tokens = hint.tokens
            anchor = hint.anchor
        # The anchor walk can be milliseconds for a megabyte-scale prompt, so
        # it happens with a copy of the hint, never under the accounting lock.
        if messages is not None and not (anchor is not None and _anchor_holds(messages, anchor)):
            # Shares the opening but does not contain the measured prompt:
            # a fork or a retry, whose divergent suffix is a cold prefill.
            return total
        return max(total - remembered_tokens, 0)

    @property
    def elephant_tokens(self) -> int:
        """Prompt size at or above which a request is an elephant."""
        tokens = self._fixed_elephant_tokens
        return max(int(ELEPHANT_TOKENS if tokens is None else tokens), 1)

    @property
    def elephant_limit(self) -> int:
        """Concurrent elephants permitted per endpoint."""
        limit = self._fixed_elephant_limit
        return max(int(ELEPHANT_LIMIT if limit is None else limit), 1)

    def is_elephant(self, tokens: int) -> bool:
        """Return True when a prompt of ``tokens`` counts as an elephant."""
        return tokens >= self.elephant_tokens

    def backlog(self, endpoint_id: str) -> int:
        """Return in-flight prefill tokens currently charged to an endpoint."""
        with self._lock:
            return self._backlog.get(endpoint_id, 0)

    def dispatched_backlog(self, endpoint_id: str) -> int:
        """Return the part of :meth:`backlog` whose requests have left the gateway."""
        with self._lock:
            return self._dispatched.get(endpoint_id, 0)

    def elephants(self, endpoint_id: str) -> int:
        """Return the number of elephants currently prefilling on an endpoint."""
        with self._lock:
            return self._elephants.get(endpoint_id, 0)

    def acquire(
        self,
        endpoint_id: str,
        tokens: int,
        *,
        affinity_key: str | None = None,
        fingerprint: str | None = None,
        anchor: tuple[int, str] | None = None,
        dispatched: bool = True,
        context_window: int | None = None,
    ) -> PrefillLease:
        """Charge a request's estimated un-cached prefill to an endpoint.

        Never blocks or refuses: admission is decided during selection, and a
        request that reached dispatch must always be allowed to proceed.

        The prompt is *not* remembered here. A hint written at dispatch would
        claim a prefix that no upstream has built yet: two overlapping turns of
        one conversation would have the second discounted against the first
        while the first is still prefilling, and a dispatch that fails would
        leave behind a hint for a prefix that was never cached. It is written by
        :meth:`release` instead, once prefill is confirmed complete.

        Args:
            endpoint_id: Endpoint about to receive the request.
            tokens: Estimated *total* prompt tokens; the cached prefix is
                discounted here.
            affinity_key: Caller identity, when known.
            fingerprint: Conversation identity, carried on the lease and stored
                with the hint when prefill completes.
            dispatched: Whether the request is already on its way to the
                endpoint. A caller that learns when the request leaves the
                gateway passes False and reports it through
                :meth:`mark_dispatched`; until then the lease counts for
                selection's spread but not against anyone's affinity ceiling.
            context_window: The route's context window, when known. The charge
                never exceeds it: an endpoint refuses a longer prompt rather
                than prefill it.

        Returns:
            The lease to hand back to :meth:`release`.
        """
        total = max(int(tokens), 0)
        charged = self.uncached_estimate(endpoint_id, total, affinity_key)
        if context_window is not None and context_window > 0:
            charged = min(charged, int(context_window))
        # The elephant count is admission, not load, so it is gated on the
        # conversation matching -- unlike ``charged``, which keeps the loose
        # caller-scoped discount #1267 shipped for routing.
        #
        # ``affinity_key`` is the API-key hash, so it spans every conversation
        # one key sends, and ``_prefix_hints`` holds a single hint per
        # (affinity_key, endpoint_id) -- whichever prefill finished last. Under
        # the loose discount a *different* conversation from the same key was
        # charged ~0 un-cached tokens and so never counted as an elephant, which
        # is precisely the traffic ELEPHANT_LIMIT exists to keep off a busy
        # replica.
        #
        # A wrong *load* estimate skews one routing draw and self-corrects; a
        # wrong admission verdict does not, which is why only this half pays for
        # the strictness. An unfingerprintable prompt (a pure-image turn) still
        # takes the loose discount, matching uncached_estimate's own contract:
        # tightening that would newly stamp genuine warm continuations as
        # elephants, which is the defect #1271 exists to prevent.
        gated = self.uncached_estimate(endpoint_id, total, affinity_key, fingerprint=fingerprint)
        elephant = self.is_elephant(gated)
        with self._lock:
            self._backlog[endpoint_id] = self._backlog.get(endpoint_id, 0) + charged
            if elephant:
                self._elephants[endpoint_id] = self._elephants.get(endpoint_id, 0) + 1
        lease = PrefillLease(
            endpoint_id=endpoint_id,
            tokens=charged,
            elephant=elephant,
            affinity_key=affinity_key,
            prompt_tokens=total,
            fingerprint=fingerprint,
            anchor=anchor,
        )
        if dispatched:
            self.mark_dispatched(lease)
        return lease

    def mark_dispatched(self, lease: PrefillLease | None, dispatched: bool = True) -> None:
        """Record whether a lease's request is out of the gateway.

        A request out of the gateway is on its way to the endpoint or there, so
        its tokens count against every other caller's affinity ceiling. One
        that waits here again -- for another key's slot after a refusal -- has
        left the endpoint, and stops counting until it is sent again.

        Idempotent, None-tolerant, and a no-op once the lease is released, so
        whatever reports the request's progress needs no bookkeeping of its own.

        Args:
            lease: The lease from :meth:`acquire`, or None.
            dispatched: True when the request has left the gateway, False when
                it waits here again.
        """
        if lease is None:
            return
        with self._lock:
            if lease.released or lease.dispatched == dispatched:
                return
            lease.dispatched = dispatched
            delta = lease.tokens if dispatched else -lease.tokens
            _add_locked(self._dispatched, lease.endpoint_id, delta)
            if lease.affinity_key is not None:
                _add_locked(self._by_caller, (lease.endpoint_id, lease.affinity_key), delta)

    def _remember_prompt_locked(
        self,
        affinity_key: str,
        endpoint_id: str,
        tokens: int,
        now: float,
        fingerprint: str | None = None,
        anchor: tuple[int, str] | None = None,
    ) -> None:
        """Record a prompt size for warm-continuation discounting. Caller holds the lock.

        ``first_seen_at`` is the age cap's start, not an attribute of the
        ``(key, endpoint)`` slot. It carries over only when the previous hint
        is still unexpired *and* belongs to the same conversation. An expired
        hint describes a cache the gateway no longer claims to know, and a
        hint from a sibling conversation describes a different prefix; letting
        either donate its age would make a fresh arrival ineligible for
        locality before it ever had a chance.
        """
        key = (affinity_key, endpoint_id)
        previous = self._prefix_hints.get(key)
        same_conversation = (
            previous is not None
            and previous.expires_at > now
            and fingerprint is not None
            and previous.fingerprint == fingerprint
        )
        self._prefix_hints[key] = _PrefixHint(
            tokens=tokens,
            expires_at=now + _PREFIX_HINT_TTL_SEC,
            fingerprint=fingerprint,
            anchor=anchor,
            first_seen_at=previous.first_seen_at if same_conversation else now,
        )
        self._prefix_hints.move_to_end(key)
        self._hint_callers.setdefault(endpoint_id, set()).add(affinity_key)
        while len(self._prefix_hints) > _PREFIX_HINT_MAX_ENTRIES:
            (evicted_caller, evicted_endpoint), _ = self._prefix_hints.popitem(last=False)
            callers = self._hint_callers.get(evicted_endpoint)
            if callers is not None:
                callers.discard(evicted_caller)
                if not callers:
                    del self._hint_callers[evicted_endpoint]

    def forget_endpoint(self, endpoint_id: str) -> None:
        """Drop every warm-prefix hint recorded against one endpoint.

        Called when an endpoint fails in a way that can mean it lost its cache
        (``routing.endpoint_health.failure_may_lose_prefix_cache``): a restart,
        an OOM, a container replaced under the same ``endpoint_id`` -- all empty
        its radix cache while leaving the hints describing it untouched. The TTL
        bounds how long a *quiet* endpoint is believed; this bounds a *broken*
        one, which can lose its cache at any point inside that window.

        Errs toward forgetting within that class: a single dropped connection
        need not mean a restart, but forgetting costs at most a discount, while
        keeping a hint for a cache that no longer exists costs a cold
        mega-prefill the interactive tier -- and that tier preempts. An endpoint
        that answered with a 4xx is up, so its hints stay.

        Costs the hints held on this endpoint, found through ``_hint_callers``,
        not a scan of every hint the tracker holds.
        """
        with self._lock:
            for affinity_key in self._hint_callers.pop(endpoint_id, ()):
                self._prefix_hints.pop((affinity_key, endpoint_id), None)

    def release(self, lease: PrefillLease | None, *, prefill_confirmed: bool = False) -> None:
        """Return a lease's tokens to an endpoint's budget.

        Idempotent and None-tolerant so callers can release at the natural point
        (first token) and again from a ``finally`` without special-casing.

        ``prefill_confirmed`` is what writes the warm-prefix hint, and it means
        exactly one thing: the gateway observed this endpoint finish prefilling
        the prompt, so there is evidence of a warm prefix there. The provider's
        cache is authoritative and may have evicted it; the hint is deliberately
        evidence with a TTL, never a promise. Releases that unwind an error or a
        client disconnect leave it False and write nothing -- a prefix nobody
        built must not discount the next request, least of all into a priority
        tier that preempts the request still building it.

        Args:
            lease: The lease from :meth:`acquire`, or None.
            prefill_confirmed: True only where the upstream has demonstrably
                finished prefill (a returned response, or the first content
                token of a stream).
        """
        if lease is None or lease.released:
            return
        with self._lock:
            if lease.released:
                return
            lease.released = True
            if prefill_confirmed and lease.affinity_key is not None:
                self._remember_prompt_locked(
                    lease.affinity_key,
                    lease.endpoint_id,
                    lease.prompt_tokens,
                    self._clock(),
                    lease.fingerprint,
                    lease.anchor,
                )
            remaining = self._backlog.get(lease.endpoint_id, 0) - lease.tokens
            if remaining > 0:
                self._backlog[lease.endpoint_id] = remaining
            else:
                self._backlog.pop(lease.endpoint_id, None)
            if lease.elephant:
                left = self._elephants.get(lease.endpoint_id, 0) - 1
                if left > 0:
                    self._elephants[lease.endpoint_id] = left
                else:
                    self._elephants.pop(lease.endpoint_id, None)
            if lease.dispatched:
                _add_locked(self._dispatched, lease.endpoint_id, -lease.tokens)
                if lease.affinity_key is not None:
                    caller = (lease.endpoint_id, lease.affinity_key)
                    _add_locked(self._by_caller, caller, -lease.tokens)

    def should_keep_affinity(
        self,
        endpoint_id: str,
        *,
        affinity_key: str | None = None,
        ceiling: int | None = None,
    ) -> bool:
        """Return True when a pinned endpoint is idle enough to keep using.

        The caller's own in-flight work is excluded from the comparison. The
        ceiling exists to keep a caller out of *someone else's* queue; breaking
        a pin because of load the caller itself put there just relocates that
        work to a cold endpoint and pays a full prefill for nothing. Without
        this, a client issuing parallel turns on one conversation would evict
        itself from its own warm endpoint.

        Only requests that have left the gateway count (:meth:`mark_dispatched`):
        one still fetching media or waiting for a slot is in no endpoint's
        queue, and counting it let a request that never reached an engine move
        every caller pinned to that engine.

        Args:
            endpoint_id: The endpoint the caller is currently pinned to.
            affinity_key: Caller identity, whose own load is discounted.
            ceiling: Foreign backlog above which the pin is dropped for this
                request. ``None`` follows ``ROUTING_PREFILL_AFFINITY_CEILING``.

        Returns:
            False when the pin should be ignored and selection re-run. The pin
            itself is left in place -- one busy moment should not cost a caller
            its cache locality for the next five minutes.
        """
        if not PREFILL_AWARE_ENABLED:
            return True
        if ceiling is None:
            ceiling = AFFINITY_BACKLOG_CEILING
        with self._lock:
            total = self._dispatched.get(endpoint_id, 0)
            own = (
                self._by_caller.get((endpoint_id, affinity_key), 0)
                if affinity_key is not None
                else 0
            )
        return (total - own) <= ceiling

    def select_index(
        self,
        keys: Sequence[str],
        weights: Sequence[float],
        tokens: int,
        rand: Callable[[], float],
        affinity_key: str | None = None,
        avoid: str | None = None,
        fingerprint: str | None = None,
        messages: Sequence[dict[str, Any]] | None = None,
        affinity_ceiling: int | None = None,
    ) -> int:
        """Pick a candidate by weight, then break toward the lighter endpoint.

        Power-of-two-choices: draw two independent weighted samples and keep
        whichever currently holds less prefill. This preserves the intent of
        configured weights (a route weighted 10x is still drawn ~10x as often)
        while making it very unlikely to land on the one endpoint that is busy
        prefilling something huge -- the single-sample weighted draw has no way
        to avoid that.

        Elephants additionally skip endpoints already at ``elephant_limit``, so
        two mega-prefills serialize across replicas instead of stacking on one.
        If every candidate is at the limit the restriction is dropped: routing
        degrades to "least loaded", never to "refuse to route".

        The load tie-break only engages once the heavier draw is carrying at
        least ``INTERVENE_TOKENS``. Route weights encode more than capacity --
        for remote providers they encode cost and contractual preference -- so
        below that floor the configured weight is left to decide and this stays
        a no-op. It intervenes for the pathology it was built for (an endpoint
        genuinely buried in prefill) and not for ordinary jitter.

        Elephant status is judged per candidate, not once for the request: the
        same prompt can be a few thousand delta tokens on the endpoint holding
        its prefix and a full cold prefill everywhere else. Judging it once
        would bar a warm continuation from the one endpoint that could serve it
        cheaply.

        Locality is a second, stricter decision stacked on the draw. The load
        numbers above use the caller-scoped discount, where a wrong estimate
        costs one draw and self-corrects. A locality verdict instead *moves the
        request and then records affinity for the next turn*, so a wrong one
        persists: ``affinity_key`` is the API-key hash and spans every
        conversation one key sends, while the hint table holds one prefix per
        (key, endpoint). Selection therefore requires ``fingerprint`` -- proof
        this is the conversation the hint belongs to -- and is skipped entirely
        when the caller cannot supply one, which is the conservative answer: an
        unfingerprintable turn keeps ordinary weighted routing.

        ``messages`` are deliberately *not* hashed here. The strict estimates
        below are cheap, cached-integer lookups; the anchor proof walks the
        whole prompt, so it runs once in :meth:`_prefer_cached`, only for the
        best candidate left by the cheap gates. Nothing in this method holds
        the accounting lock while hashing.

        Args:
            keys: Candidate endpoint ids, parallel to ``weights``.
            weights: Positive selection weights, parallel to ``keys``.
            tokens: Estimated *total* prompt tokens for this request.
            rand: Zero-argument callable returning a float in [0, 1).
            affinity_key: Caller identity, used to discount a warm prefix.
            avoid: Endpoint already judged too backlogged for this caller.
                Dropped from the candidates when anything else remains --
                a weighted draw would otherwise re-pick it a fair fraction of
                the time, undoing the decision that was just made.
            fingerprint: Conversation identity, required for a locality
                preference. None disables locality and keeps the draw.
            messages: This request's messages, to additionally require that it
                still contains the remembered prompt (see
                :meth:`uncached_estimate`).

        Returns:
            Index into ``keys`` of the selected candidate.
        """
        count = len(keys)
        if count == 0:
            raise ValueError("select_index requires at least one candidate")
        if count == 1:
            return 0

        eligible = list(range(count))
        if avoid is not None:
            remaining = [i for i in eligible if keys[i] != avoid]
            if remaining:
                eligible = remaining
        if PREFILL_AWARE_ENABLED:
            # Keyed by candidate index, not by position in ``eligible``: ``avoid``
            # may already have dropped entries, so a positional list would be
            # shorter than ``count`` while the loop below still indexes it with
            # indices into ``keys``.
            # Computed before taking the lock; uncached_estimate locks too.
            # Gated on the fingerprint as in ``acquire``: judged on the loose
            # discount, a sibling conversation looked warm here and kept an
            # endpoint at its elephant limit eligible, and ``acquire`` then
            # counted it as one more elephant on that endpoint.
            elephant_here = {
                i: self.is_elephant(
                    self.uncached_estimate(keys[i], tokens, affinity_key, fingerprint=fingerprint)
                )
                for i in eligible
            }
            if any(elephant_here.values()):
                with self._lock:
                    unsaturated = [
                        i
                        for i in eligible
                        if not elephant_here[i]
                        or self._elephants.get(keys[i], 0) < self.elephant_limit
                    ]
                if unsaturated:
                    eligible = unsaturated

        first = _weighted_pick(eligible, weights, rand)
        if not PREFILL_AWARE_ENABLED:
            return first
        second = _weighted_pick(eligible, weights, rand)
        load_tie_break = False
        if first != second:
            with self._lock:
                first_load = self._backlog.get(keys[first], 0)
                second_load = self._backlog.get(keys[second], 0)
            if max(first_load, second_load) < INTERVENE_TOKENS:
                chosen = first
            else:
                chosen = first if first_load <= second_load else second
                # The draw's preference lost to the load comparison, so the
                # load judgement is what moved the request. Locality must not
                # undo it.
                load_tie_break = chosen != first
        else:
            chosen = first
        locality_here: dict[int, int] | None = None
        if fingerprint is not None:
            # Cheap evidence only: a cached integer per endpoint, fingerprint
            # matched but with no anchor walk. The expensive proof is deferred
            # until one candidate survives the gates in ``_prefer_cached``.
            locality_here = {
                i: self.uncached_estimate(
                    keys[i],
                    tokens,
                    affinity_key,
                    fingerprint=fingerprint,
                )
                for i in eligible
            }
        return self._prefer_cached(
            chosen,
            eligible,
            keys,
            locality_here,
            weights,
            tokens=tokens,
            affinity_key=affinity_key,
            affinity_ceiling=affinity_ceiling,
            load_tie_break=load_tie_break,
            messages=messages,
            fingerprint=fingerprint,
        )

    def _foreign_backlog_locked(self, endpoint_id: str, affinity_key: str | None) -> int:
        """Return an endpoint's backlog without the caller's own load.

        Only requests that have left the gateway count, as in
        :meth:`should_keep_affinity`: one still fetching media or waiting for a
        slot is in no endpoint's queue. Caller holds the lock.
        """
        total = self._dispatched.get(endpoint_id, 0)
        own = self._by_caller.get((endpoint_id, affinity_key), 0) if affinity_key is not None else 0
        return total - own

    def _locality_within_max_age(
        self,
        endpoint_id: str,
        affinity_key: str | None,
        now: float | None,
    ) -> bool:
        """Return whether the conversation may still prefer this endpoint.

        The age is measured from the first time the conversation landed on the
        endpoint, which the hint preserves across its own refreshes. A
        conversation with no hint there, or one whose hint has aged out, is
        free to move. ``LOCALITY_MAX_AGE_SEC <= 0`` means no cap, matching the
        registry's documented "0 removes the cap" semantics (and the affinity
        pin's own maximum age).
        """
        if affinity_key is None or LOCALITY_MAX_AGE_SEC <= 0:
            return True
        # The hint's clock is the tracker's own clock (see ``acquire``), so
        # the comparison must use that one.
        current = self._clock() if now is None else now
        with self._lock:
            hint = self._prefix_hints.get((affinity_key, endpoint_id))
            if hint is None:
                return True
            first_seen = hint.first_seen_at
        if first_seen <= 0.0:
            return True
        return (current - first_seen) <= LOCALITY_MAX_AGE_SEC

    def _anchor_holds_for(
        self,
        endpoint_id: str,
        affinity_key: str | None,
        fingerprint: str | None,
        messages: Sequence[dict[str, Any]],
    ) -> bool:
        """Verify the surviving candidate's remembered prefix against ``messages``.

        This walks the prompt, so it is called at most once per selection and
        never while the accounting lock is held: the hint is copied under the
        lock and the walk happens afterwards. No hint, an expired hint, a hint
        from another conversation or one without an anchor all fail closed --
        a gateway-observed prefix is evidence, never proof of what the provider
        still holds.
        """
        if affinity_key is None:
            return False
        with self._lock:
            hint = self._prefix_hints.get((affinity_key, endpoint_id))
            if hint is None or hint.expires_at <= self._clock():
                return False
            if fingerprint is not None and hint.fingerprint != fingerprint:
                return False
            anchor = hint.anchor
        return anchor is not None and _anchor_holds(messages, anchor)

    def _prefer_cached(
        self,
        chosen: int,
        eligible: list[int],
        keys: Sequence[str],
        uncached: dict[int, int] | None,
        weights: Sequence[float],
        *,
        tokens: int,
        affinity_key: str | None = None,
        affinity_ceiling: int | None = None,
        load_tie_break: bool = False,
        messages: Sequence[dict[str, Any]] | None = None,
        fingerprint: str | None = None,
    ) -> int:
        """Return ``chosen``, or a comparable candidate holding more of the prefix.

        Route selection had a locality signal already -- ``uncached_estimate``
        knows how much of this caller's prompt each endpoint must prefill -- but
        it was used only to discount load and gate elephants, so a warm
        conversation could be sent to a cold replica by a weighted draw that saw
        nothing but weights and backlog.

        ``uncached`` is the *strict* estimate (see :meth:`select_index`), and
        ``None`` means the caller could not be fingerprinted. Selection then
        falls back to the draw: a wrong locality verdict moves the request and
        then records affinity, so it is not the self-correcting kind of error a
        load estimate is.

        Deliberately not a hard pin, in three ways:

        - the candidate must be an ordinary admissible one (the elephant and
          ``avoid`` filters have already run);
        - it must save at least :data:`LOCALITY_MIN_SAVING_TOKENS` against the
          drawn candidate;
        - its weight must be comparable to the drawn candidate's, measured
          symmetrically as ``min(w_i, w_chosen) / max(w_i, w_chosen) >=
          :data:`LOCALITY_MIN_WEIGHT_SHARE``, so locality refines a choice
          between comparable candidates instead of overriding a cost or
          operator preference in either direction;
        - it must not be carrying a foreign backlog past
          :data:`AFFINITY_BACKLOG_CEILING` -- past that the queue costs more
          than the prefill it saves, which is the same judgement
          :meth:`should_keep_affinity` makes for a sticky pin;
        - it must not reverse a load tie-break: when the draw already moved
          the request off a busy endpoint, moving it back to save a prefix
          costs more than it saves;
        - and the conversation must not have been on that endpoint for longer
          than :data:`LOCALITY_MAX_AGE_SEC`, the same cap the affinity pin
          carries.

        The backlog comparison is symmetric: a candidate already carrying more
        foreign prefill than the drawn endpoint, above the load-intervention
        floor, is skipped whatever order the two weighted draws came in. The
        earlier ``load_tie_break`` flag only covered the order where the first
        draw lost to the load comparison; draws (cold, warm) and (cold, cold)
        still moved the request into the busy queue.

        ``uncached`` is gateway-observed evidence, not a claim about the
        provider's cache. The prompt anchor is verified only for the single
        best candidate left by these cheap gates, outside the accounting lock.
        """
        if not LOCALITY_ENABLED:
            return chosen
        chosen_cost = None if uncached is None else uncached.get(chosen)
        if chosen_cost is None or len(eligible) < 2:
            return chosen
        chosen_weight = max(weights[chosen], 0.0)
        if chosen_weight <= 0.0:
            return chosen
        if load_tie_break:
            # The draw already moved this request off a busy endpoint because
            # of load. Moving it back to save a prefix would put it in the
            # queue it just left, and the queue costs more than the prefill it
            # saves. The load judgement wins.
            return chosen
        # Filter first, then take the lowest strict cost among the survivors.
        # Picking the globally cheapest candidate first and gating it afterwards
        # would miss a second cache-warm candidate that clears both gates when
        # the cheapest one fails one -- a model with three or more ordinary
        # candidates would keep sending warm conversations cold.
        with self._lock:
            # The caller's own in-flight load is excluded, as
            # :meth:`should_keep_affinity` excludes it for a sticky pin:
            # breaking a caller's affinity because of the load the caller
            # itself put there relocates that work to a cold endpoint and pays
            # a full prefill for nothing. The drawn endpoint is included too:
            # the comparison must work in both draw orders.
            backlogs = {i: self._foreign_backlog_locked(keys[i], affinity_key) for i in eligible}
        # The cheap estimates above match the conversation fingerprint, but a
        # key can have different branches of that conversation on different
        # endpoints. If the drawn endpoint's branch does not contain this
        # prompt, its apparent cache saving must not hide a genuinely warm
        # alternative. Defer that proof until the gates show that an alternative
        # could save a material amount against a cold request; this avoids an
        # anchor walk on the usual no-op selection path.
        if (
            messages is not None
            and chosen_cost < tokens
            and any(
                i != chosen
                and uncached.get(i) is not None
                and tokens - uncached[i] >= LOCALITY_MIN_SAVING_TOKENS
                and max(weights[i], 0.0) > 0.0
                and min(max(weights[i], 0.0), chosen_weight)
                / max(max(weights[i], 0.0), chosen_weight)
                >= LOCALITY_MIN_WEIGHT_SHARE
                and backlogs[i] <= (affinity_ceiling or AFFINITY_BACKLOG_CEILING)
                and not (
                    max(backlogs[i], backlogs[chosen]) >= INTERVENE_TOKENS
                    and backlogs[i] > backlogs[chosen]
                )
                and self._locality_within_max_age(keys[i], affinity_key, None)
                for i in eligible
            )
            and not self._anchor_holds_for(keys[chosen], affinity_key, fingerprint, messages)
        ):
            chosen_cost = tokens
        best, best_cost = chosen, chosen_cost
        for i in eligible:
            if i == chosen:
                continue
            candidate_weight = max(weights[i], 0.0)
            if candidate_weight <= 0.0:
                continue
            larger_weight = max(candidate_weight, chosen_weight)
            if min(candidate_weight, chosen_weight) / larger_weight < LOCALITY_MIN_WEIGHT_SHARE:
                # Either candidate is the operator's preference by more than a
                # prefix-cache hit is worth. Leave the decision with the weights.
                continue
            if backlogs[i] > (affinity_ceiling or AFFINITY_BACKLOG_CEILING):
                # Past that the queue costs more than the prefill it saves,
                # the same judgement :meth:`should_keep_affinity` makes for a
                # sticky pin.
                continue
            if max(backlogs[i], backlogs[chosen]) >= INTERVENE_TOKENS and (
                backlogs[i] > backlogs[chosen]
            ):
                # This endpoint is carrying more of somebody else's prefill
                # than the drawn one, past the load-intervention floor. Moving
                # here would undo the load decision whichever candidate the
                # weighted draw sampled first.
                continue
            if not self._locality_within_max_age(keys[i], affinity_key, None):
                # This conversation has been on that endpoint for longer than
                # the cap the affinity pin carries, so a reweight or a
                # recovery must be able to reach it.
                continue
            cost = uncached.get(i)
            if cost is not None and cost < best_cost:
                best, best_cost = i, cost
        if best == chosen or chosen_cost - best_cost < LOCALITY_MIN_SAVING_TOKENS:
            return chosen
        if messages is not None and not self._anchor_holds_for(
            keys[best], affinity_key, fingerprint, messages
        ):
            # The cheap hint said warm; the prompt says otherwise. One walk of
            # this prompt, for one candidate, after all the cheap gates.
            return chosen
        return best

    def snapshot(self) -> dict[str, dict[str, int]]:
        """Return a copy of current per-endpoint load, for logging and admin views."""
        with self._lock:
            return {
                endpoint_id: {
                    "prefill_tokens": tokens,
                    "elephants": self._elephants.get(endpoint_id, 0),
                }
                for endpoint_id, tokens in self._backlog.items()
            }


def _add_locked(counts: dict[Any, int], key: Any, delta: int) -> None:
    """Add ``delta`` to one counter, dropping it at zero. Caller holds the lock."""
    remaining = counts.get(key, 0) + delta
    if remaining > 0:
        counts[key] = remaining
    else:
        counts.pop(key, None)


def _weighted_pick(
    eligible: Sequence[int],
    weights: Sequence[float],
    rand: Callable[[], float],
) -> int:
    """Draw one index from ``eligible`` in proportion to its weight.

    Args:
        eligible: Candidate indices into ``weights``.
        weights: Selection weights.
        rand: Zero-argument callable returning a float in [0, 1).

    Returns:
        The chosen index. Falls back to the last eligible index when weights sum
        to zero or floating-point drift leaves the draw past the final bucket.
    """
    total = sum(max(weights[i], 0.0) for i in eligible)
    if total <= 0:
        return eligible[-1]
    threshold = rand() * total
    cumulative = 0.0
    for i in eligible:
        cumulative += max(weights[i], 0.0)
        if threshold <= cumulative:
            return i
    return eligible[-1]
