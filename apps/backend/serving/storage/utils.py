"""Pure utility functions for the storage layer.

These functions have no database dependencies and can be imported safely
without constructing storage clients.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from bisect import bisect_left
from collections import Counter

try:
    from _collections import _count_elements as _c_count_elements
except ImportError:  # pragma: no cover - non-CPython fallback
    _c_count_elements = None
from typing import Any

from serving.accounting import Money, get_accounting_policy


def json_safe(value: Any) -> Any:
    """Recursively replace non-finite floats with ``None`` for JSON storage."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_safe(v) for v in value]
    if isinstance(value, tuple):
        return [json_safe(v) for v in value]
    return value


def like_escape(text: str) -> str:
    """*text* with the ``LIKE`` wildcards and the backslash escape taken literally."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# User-role messages that coding agents -- Claude Code especially -- inject
# into the conversation but the human never typed. They arrive wrapped in one of
# these XML-ish tags (harness context, reminders, environment dumps, slash
# command / bash echoes). This is a deliberately conservative blocklist: an
# unrecognized wrapper is *counted* (a harmless over-count) rather than risk
# dropping a genuine turn, so ``num_user_turns`` only ever over-includes and
# never hides real usage. Extend it as new injected wrappers surface in the logs.
_INJECTED_USER_TAGS = frozenset(
    {
        "system-reminder",
        "task-notification",
        "system-notice",
        "system-notification",
        "system-injection",
        "system-interrupt",
        "environment_details",
        "environment_context",
        "recommended_plugins",
        "turn_aborted",
        "codex_internal_context",
        "context_usage",
        "rules_snapshot",
        "behaviour_rules_reminder",
        "command-name",
        "command-message",
        "command-args",
        "command-contents",
        "local-command-stdout",
        "local-command-stderr",
        "bash-input",
        "bash-stdout",
        "bash-stderr",
    }
)
_INJECTED_TAG_ALTERNATION = "|".join(sorted(re.escape(t) for t in _INJECTED_USER_TAGS))
# The two ends of a well-formed injected block ``<tag ...>...</tag>``.
_INJECTED_OPEN_RE = re.compile(rf"<(?P<tag>{_INJECTED_TAG_ALTERNATION})\b", re.IGNORECASE)
_INJECTED_CLOSE_RE = re.compile(rf"</(?P<tag>{_INJECTED_TAG_ALTERNATION})>", re.IGNORECASE)
# A leading injected open tag with no matching close (e.g. a truncated block):
# treat the whole remainder as injected.
_INJECTED_OPEN_LEAD_RE = re.compile(
    rf"^\s*<(?:{_INJECTED_TAG_ALTERNATION})\b.*$",
    re.DOTALL | re.IGNORECASE,
)
# Untagged harness messages: injected instructions/notices with no XML wrapper.
_INJECTED_LEAD_RES = (
    re.compile(r"^\s*\[System:", re.IGNORECASE),
    re.compile(r"^\s*\[IMPORTANT:\s*The user has invoked", re.IGNORECASE),
    re.compile(r"^\s*CRITICAL:\s*Respond with TEXT ONLY", re.IGNORECASE),
)
# Claude Code delivers a message the user queued mid-turn wrapped inside a
# ``<system-reminder>`` carrying this exact marker. It is a genuine human turn,
# so it counts despite the wrapper that would otherwise exclude it.
_QUEUED_USER_MSG_MARKER = "The user sent the following message:"


def _tag_key(name: str) -> str:
    """Fold a matched tag name as ``re.IGNORECASE`` does, for comparing two of them."""
    # ``İ`` matches ``i``, but lower() makes it two characters.
    return name.replace("\u0130", "i").lower()


def _strip_injected_blocks(text: str) -> str:
    """Remove each ``<tag ...>...</tag>`` block of an injected tag, in linear time.

    A block runs from an open tag to the first close of the same tag after it.
    One regex for the whole block scans to the end of the text for every open
    tag that is never closed, and this runs on the event loop for every logged
    request.
    """
    closes: dict[str, list[int]] = {}
    for close in _INJECTED_CLOSE_RE.finditer(text):
        closes.setdefault(_tag_key(close["tag"]), []).append(close.start())
    if not closes:
        return text
    kept: list[str] = []
    pos = 0
    head_end = -1
    opened = _INJECTED_OPEN_RE.search(text)
    while opened is not None:
        # An open tag with no close is text, and its attributes may hold
        # another open tag: go on right after its name.
        resume = opened.end()
        if head_end < resume:
            head_end = text.find(">", resume)
            if head_end == -1:
                break
        starts = closes.get(_tag_key(opened["tag"]), [])
        i = bisect_left(starts, head_end + 1)
        if i < len(starts):
            kept.append(text[pos : opened.start()])
            pos = resume = starts[i] + len(opened["tag"]) + len("</>")
        opened = _INJECTED_OPEN_RE.search(text, resume)
    kept.append(text[pos:])
    return "".join(kept)


def _is_genuine_user_turn(message: dict[str, Any]) -> bool:
    """Return True when a user-role message is a turn the human actually typed.

    Coding agents -- Claude Code especially -- send many messages with
    ``role: "user"`` that the human never typed: harness context and
    instructions wrapped in tags such as ``<system-reminder>`` /
    ``<task-notification>`` / ``<environment_details>`` (and ``[System: ...]`` or
    text-only-response templates with no wrapper), plus Anthropic tool results
    delivered as user-role messages whose content is entirely ``tool_result``
    blocks. Counting those inflates ``num_user_turns`` far past the number of
    turns the human took.

    A message counts as a genuine turn when real human-authored text remains
    after the injected spans (see :data:`_INJECTED_USER_TAGS`) are removed. A
    message mixing typed text with an injected block still counts -- e.g. a
    question with a ``<system-reminder>`` appended, or a ``<context_usage>``
    preamble prefixed to the user's text. The one wrapped form that counts
    despite living inside a ``<system-reminder>`` is a message the user queued
    mid-turn, which Claude Code marks with ``"The user sent the following
    message:"``. A message carrying a non-text attachment (image, audio, file,
    ...) also counts, since the human sent it even when there is no text.
    """
    content = message.get("content")
    if isinstance(content, list):
        # A non-text, non-tool_result content block (image/audio/file/...) is
        # something the human attached, so the message is a genuine turn even
        # when it carries no text.
        for block in content:
            if isinstance(block, dict):
                block_type = block.get("type")
                if block_type and block_type not in ("text", "tool_result"):
                    return True
    text = _message_text(content)
    if text is None:
        # No usable text and no attachment: not a turn the human took (e.g. a
        # pure Anthropic tool_result carrier, or an empty/content-less message).
        return False
    if _QUEUED_USER_MSG_MARKER in text:
        return True
    if "<" not in text:
        lead = text.lstrip()
        if not lead:
            return False
        return not (lead[0] in "[Cc" and any(pat.match(lead) for pat in _INJECTED_LEAD_RES))
    stripped = _strip_injected_blocks(text)
    lead = stripped.lstrip()
    if not lead:
        return False
    if lead[0] in "[Cc" and any(pat.match(lead) for pat in _INJECTED_LEAD_RES):
        return False
    return _INJECTED_OPEN_LEAD_RE.match(lead) is None


def conversation_shape(
    prompt: list[dict[str, Any]] | str | None,
) -> tuple[int | None, int | None, int | None]:
    """Derive ``(num_turns, num_user_turns, num_tool_calls)`` from a prompt.

    Computed once at log time so the admin list query can read three cheap
    integer columns instead of de-TOASTing the full request payload per row.
    ``num_turns`` counts all messages, ``num_user_turns`` counts only user-role
    messages the human actually typed, and ``num_tool_calls`` sums tool calls
    across messages. User-role messages that coding agents inject rather than the
    human sending them -- harness reminders/context wrapped in tags like
    ``<system-reminder>``, and Anthropic tool results carried as user-role
    ``tool_result`` messages -- are excluded from ``num_user_turns`` (see
    :func:`_is_genuine_user_turn`); otherwise a long Claude Code session's
    resent history would report hundreds of "user turns". Both the OpenAI shape
    (an assistant ``tool_calls`` array) and the Anthropic Messages shape used by
    Claude Code (``tool_use`` content blocks) are counted for ``num_tool_calls``,
    so it is accurate regardless of which API surface the request came in on.

    Returns ``(None, None, None)`` when ``prompt`` is not a chat-style messages
    list — e.g. a raw completion string, or an embedding input such as a list
    of strings/token-id arrays. Only dict-shaped (message-like) elements are
    counted, and a list with none of them is treated as non-chat so the admin
    UI shows ``—`` rather than a misleading zero-turn conversation.
    """
    if not isinstance(prompt, list):
        return None, None, None
    num_turns = 0
    num_user_turns = 0
    num_tool_calls = 0
    for message in prompt:
        if not isinstance(message, dict):
            continue
        num_turns += 1
        if message.get("role") == "user" and _is_genuine_user_turn(message):
            num_user_turns += 1
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            num_tool_calls += len(tool_calls)
        # Anthropic Messages format (e.g. Claude Code) carries tool calls as
        # ``tool_use`` content blocks rather than an OpenAI ``tool_calls`` array.
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    num_tool_calls += 1
    if num_turns == 0:
        return None, None, None
    return num_turns, num_user_turns, num_tool_calls


# Leading "You are <token>" opener, captured from the start of a system prompt.
_YOU_ARE_RE = re.compile(r"^\s*you\s+are\s+(?P<name>\S+)", re.IGNORECASE)
# A plausible agent name: starts with a letter, then letters/digits/.-_ only.
_AGENT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*$")
# Generic fillers that follow "You are" in non-agent prompts (e.g. "You are a
# helpful assistant"). These are rejected so the column carries real agent
# identities rather than noise.
_GENERIC_AGENT_WORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "my",
        "your",
        "our",
        "his",
        "her",
        "its",
        "their",
        "this",
        "that",
        "one",
        "no",
        "not",
        "only",
        "just",
        "also",
        "now",
        "here",
        "currently",
        "being",
        "going",
        "to",
        "in",
        "on",
        "at",
        "about",
        "very",
        "really",
        "always",
        "never",
        # Verbs/adjectives that commonly follow "You are" in generic prompts
        # ("You are designed to ...", "You are a helpful assistant"). None are
        # plausible agent names, so filtering them avoids false positives.
        "designed",
        "programmed",
        "trained",
        "built",
        "created",
        "developed",
        "made",
        "powered",
        "tasked",
        "meant",
        "supposed",
        "expected",
        "required",
        "allowed",
        "able",
        "capable",
        "responsible",
        "running",
        "working",
        "operating",
        "acting",
        "helping",
        "assisting",
        "chatting",
        "talking",
        "interacting",
        "part",
        "helpful",
        "harmless",
        "honest",
        "friendly",
        "knowledgeable",
        "free",
        "welcome",
        "encouraged",
        "instructed",
        "authorized",
        "permitted",
        "forbidden",
        "prohibited",
        "representing",
        "professional",
        "specialized",
        "expert",
        "assistant",
        "concise",
        "accurate",
        "precise",
        "thorough",
        "polite",
        "patient",
        "reliable",
        "efficient",
        "smart",
        "intelligent",
    }
)


def _message_text(content: Any) -> str | None:
    """Flatten a message ``content`` field to plain text, or None if empty.

    Handles both the plain-string form and the structured content-block form
    (OpenAI/Anthropic), concatenating the textual blocks.
    """
    if isinstance(content, str):
        return content or None
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        joined = " ".join(parts).strip()
        return joined or None
    return None


#: Characters counted between two turns of the event loop: a few milliseconds.
_COUNT_SLICE_CHARS = 64 * 1024


#: Upper bounds for the ``set(text) + text.count`` shortcut so worst-case work stays bounded.
_SHORT_ENTROPY_MAX_CHARS = 512
_SHORT_ENTROPY_MAX_UNIQUE = 48


def _shannon_entropy_sync(text: str) -> float:
    """Return Shannon entropy synchronously for short slices (<= ``_COUNT_SLICE_CHARS``)."""
    if not text:
        return 0.0
    n = len(text)
    log2 = math.log2
    if n <= _SHORT_ENTROPY_MAX_CHARS and text.isascii():
        unique = set(text)
        if len(unique) <= _SHORT_ENTROPY_MAX_UNIQUE:
            count = text.count
            acc = 0.0
            for ch in unique:
                c = count(ch)
                acc += c * log2(c)
            entropy = log2(n) - acc / n
            return 0.0 if entropy <= 0.0 else entropy
    if _c_count_elements is not None:
        counts: dict[str, int] = {}
        _c_count_elements(counts, text)
        values = counts.values()
    else:
        values = Counter(text).values()
    acc = 0.0
    for c in values:
        acc += c * log2(c)
    entropy = log2(n) - acc / n
    return 0.0 if entropy <= 0.0 else entropy


async def _shannon_entropy(text: str) -> float:
    """Return the Shannon entropy (bits per character) of ``text``.

    ``0.0`` for empty text. A single repeated character is ``0.0``; varied
    natural-language text runs ~4 bits/char, so a low value flags structured or
    repetitive machine-generated content.

    Counting takes some 40 ms per million characters and holds the GIL, so a
    thread would not free the event loop either. The text is counted in slices,
    and the loop gets a turn between them.
    """
    if not text:
        return 0.0
    n = len(text)
    if n <= _COUNT_SLICE_CHARS:
        return _shannon_entropy_sync(text)
    counts: Counter[str] = Counter()
    for start in range(0, n, _COUNT_SLICE_CHARS):
        if start:
            await asyncio.sleep(0)
        counts.update(text[start : start + _COUNT_SLICE_CHARS])
    inv_n = 1.0 / n
    log2 = math.log2
    return -sum((c * inv_n) * log2(c * inv_n) for c in counts.values())


def _latest_user_message_normalized(
    prompt: list[dict[str, Any]] | str | None,
) -> str | None:
    if not isinstance(prompt, list):
        return None
    text: str | None = None
    for message in reversed(prompt):
        if isinstance(message, dict) and message.get("role") == "user":
            text = _message_text(message.get("content"))
            break
    if not text:
        return None
    return text.strip() or None


def user_message_stats_if_short(
    prompt: list[dict[str, Any]] | str | None,
) -> tuple[int | None, float | None, int | None] | None:
    """Compute :func:`user_message_stats` synchronously when within ``_COUNT_SLICE_CHARS``.

    Returns ``None`` only when the newest user message exceeds ``_COUNT_SLICE_CHARS``
    and requires yielding slices via ``await user_message_stats(prompt)``.
    """
    normalized = _latest_user_message_normalized(prompt)
    if normalized is None:
        return None, None, None
    if len(normalized) > _COUNT_SLICE_CHARS:
        return None
    digest = hashlib.blake2b(normalized.encode("utf-8", "ignore"), digest_size=8).digest()
    return (
        len(normalized),
        _shannon_entropy_sync(normalized),
        int.from_bytes(digest, "big", signed=True),
    )


async def user_message_stats(
    prompt: list[dict[str, Any]] | str | None,
) -> tuple[int | None, float | None, int | None]:
    """Derive ``(chars, entropy, hash)`` for the latest user message in a prompt.

    Computed once at log time (like :func:`conversation_shape`) so the automation
    score can read cheap columns instead of de-TOASTing the full payload per row.
    The metrics describe the **newest user-role message** -- the actual new input
    that request carries, since each chat request resends the prior history:

    * ``chars`` -- character length of the flattened message text;
    * ``entropy`` -- Shannon entropy (bits/char) of that text;
    * ``hash`` -- a stable signed 64-bit BLAKE2b hash of the stripped text, used
      to detect a user resending the same/near-identical message across requests.

    Returns ``(None, None, None)`` when ``prompt`` is not a chat-style messages
    list or carries no non-empty user message (e.g. embeddings, raw completions).
    """
    normalized = _latest_user_message_normalized(prompt)
    if normalized is None:
        return None, None, None
    digest = hashlib.blake2b(normalized.encode("utf-8", "ignore"), digest_size=8).digest()
    entropy = (
        _shannon_entropy_sync(normalized)
        if len(normalized) <= _COUNT_SLICE_CHARS
        else await _shannon_entropy(normalized)
    )
    return len(normalized), entropy, int.from_bytes(digest, "big", signed=True)


def _first_sentence(text: str) -> str:
    """Return the leading sentence of ``text`` (up to the first sentence end or newline).

    Leading whitespace is ignored first, so a prompt that begins with a blank
    line (common in triple-quoted templates) does not yield an empty sentence.
    A ``.`` ends the sentence only when followed by whitespace or end-of-text,
    so an intra-name dot (e.g. ``"openClaw.beta"``) does not split the name.
    """
    text = text.lstrip()
    match = re.search(r"[!?\n]|\.(?=\s|$)", text)
    return text[: match.start()] if match else text


# Agent-name characters (per ``_AGENT_NAME_RE``); used to bound wrapper markers
# so a declared name that merely starts with a marker (e.g. ``"Hermes-2"``,
# ``"openClaw.beta"``) is not collapsed to the wrapper label.
_NAME_CHARS = "A-Za-z0-9._-"


def _wrapper_client_from_first_sentence(text: str) -> str | None:
    r"""Return a wrapper client's canonical name if its marker is in the first sentence.

    Wrapper clients (openClaw/Hermes/pi) name themselves by a distinctive marker
    in the opening sentence and typically embed the opener of the agent they
    wrap (e.g. ``"You are Claude Code, running under openClaw"``), so they are
    matched ahead of the ``"You are <Name>"`` opener and reported instead of the
    wrapped agent. Only these unambiguous markers are matched here — common
    agents are left to the opener so an incidental mention does not override a
    genuinely declared identity. Matching is case-insensitive and scoped to the
    opening sentence, so a marker deeper in a long prompt does not match.

    Markers are bounded by ``_NAME_CHARS`` rather than ``\b`` so a declared name
    that merely starts with a marker followed by a name separator — e.g.
    ``"Hermes-2"`` or ``"openClaw.beta"`` — is left to the opener and preserved
    in full. ``pi`` is additionally too short and ambiguous for a bare match (it
    would catch ``"explains pi"``), so it requires the wrapper phrase
    ``"inside pi"``.
    """
    sentence = _first_sentence(text).lower()

    def has(marker: str) -> bool:
        pattern = rf"(?<![{_NAME_CHARS}]){re.escape(marker)}(?![{_NAME_CHARS}])"
        return re.search(pattern, sentence) is not None

    if has("openclaw"):
        return "openClaw"
    if has("hermes"):
        return "Hermes"
    if re.search(rf"(?<![{_NAME_CHARS}])inside\s+pi(?![{_NAME_CHARS}])", sentence):
        return "pi"
    return None


# Text Hermes Agent writes into every system prompt it builds, whatever the
# opening says. Hermes opens its prompt with the user's ``SOUL.md``, which
# starts with "You are Hermes Agent" only until the user replaces it with a
# persona of their own (``"You are Lily, ..."``, ``"# Identity"``, ...); after
# that the opening sentence no longer names Hermes, and its requests were
# labelled by the persona or, with no usable opener, by the User-Agent (often a
# bare ``node``). The help paragraph that follows the identity (Hermes since
# mid-2026) and the end marker of its runtime-environment block (since
# 2026-09) are emitted by Hermes itself, so either one identifies the client.
# They are matched exactly, case-sensitively: they are generated text, not
# prose a user would type.
_HERMES_PROMPT_SIGNATURES = (
    "For help with Hermes Agent itself",
    "<!-- End Hermes runtime environment -->",
)


def _is_hermes_prompt(text: str) -> bool:
    """Return True when ``text`` carries text only Hermes Agent's prompt builder emits."""
    return any(signature in text for signature in _HERMES_PROMPT_SIGNATURES)


# Clients that announce themselves with a descriptive opener rather than a
# ``"You are <Name>"`` opener, so ``_name_from_opener`` yields a generic filler.
# Each marker maps to the canonical client label used by the frontend
# ``parseClientTool`` (e.g. ``codex-cli/…`` → ``"codex"``), so the admin UI shows
# the same name whether the client is identified by its system prompt or its
# ``User-Agent``. Each pattern is anchored (``^``) to the client's own opener
# self-description, not merely an occurrence of the phrase: an unanchored match
# would label any prompt that *mentions* the tool — e.g. ``"You are a helpful
# assistant for Codex CLI users"`` or the instruction ``"When running in the
# Codex CLI, keep outputs concise"`` — as the client, and since the admin UI
# prefers ``agent`` over ``User-Agent`` that would suppress the User-Agent
# fallback and corrupt other clients' labels. The trailing ``_NAME_CHARS``
# lookaround keeps the marker from matching inside a larger token, and matching
# is case-insensitive. ``Codex`` opens with ``"You are a coding agent running in
# the Codex CLI"``, whose first token after ``"You are"`` is the filler ``"a"``.
_PHRASE_CLIENT_MARKERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"^\s*you\s+are\s+a\s+coding\s+agent\s+running\s+in\s+"
            rf"(?:the\s+)?codex[\s_-]+cli(?![{_NAME_CHARS}])",
            re.IGNORECASE,
        ),
        "codex",
    ),
)


def _phrase_client_from_first_sentence(text: str) -> str | None:
    """Return a client label when a known opener self-description starts the first sentence.

    A fallback for clients whose opener does not declare a name (see
    ``_PHRASE_CLIENT_MARKERS``). Each marker is anchored to the start of the
    opening sentence, so only the client's own opener matches — an incidental
    mention of the tool later in the sentence (or in pasted content) does not.
    Consulted only after the ``"You are <Name>"`` opener yields no usable name,
    so a genuinely declared identity still wins.
    """
    sentence = _first_sentence(text)
    for pattern, name in _PHRASE_CLIENT_MARKERS:
        if pattern.search(sentence):
            return name
    return None


def _name_from_opener(text: str) -> str | None:
    """Return the name declared by a ``"You are <Name>"`` opener, or None.

    Only the first token after ``"You are"`` is taken, it must look like a name
    (leading letter; letters/digits/``.-_``; at most 32 chars) and must not be a
    generic filler such as ``"a"``/``"the"`` or a common role verb/adjective
    such as ``"helpful"``/``"designed"``.
    """
    match = _YOU_ARE_RE.match(text)
    if match is None:
        return None
    name = match.group("name").strip("\"'`*.,;:!?()[]{}<>")
    if not name or len(name) > 32:
        return None
    if name.lower() in _GENERIC_AGENT_WORDS:
        return None
    if not _AGENT_NAME_RE.match(name):
        return None
    return name


def _agent_name_from_text(text: str | None) -> str | None:
    """Return the agent name for a system prompt, or None.

    A wrapper client named in the opening sentence (see
    ``_wrapper_client_from_first_sentence``) takes precedence, since those
    clients wrap another agent and would otherwise be mislabeled by the generic
    opener. Next, a prompt carrying Hermes Agent's own generated text anywhere
    (see ``_HERMES_PROMPT_SIGNATURES``) is Hermes, whatever persona its
    ``SOUL.md`` opens with. Otherwise the name declared by a ``"You are <Name>"``
    opener is used (see ``_name_from_opener``). When the opener yields no usable
    name, a known phrase marker in the opening sentence (see
    ``_phrase_client_from_first_sentence``) is used as a fallback — covering
    clients such as Codex that announce themselves descriptively
    (``"You are a coding agent running in the Codex CLI"``) rather than by a
    ``"You are <Name>"`` opener.
    """
    if not isinstance(text, str):
        return None
    wrapper_name = _wrapper_client_from_first_sentence(text)
    if wrapper_name is not None:
        return wrapper_name
    if _is_hermes_prompt(text):
        return "Hermes"
    name = _name_from_opener(text)
    if name is not None:
        return name
    return _phrase_client_from_first_sentence(text)


def agent_name_from_prompt(
    prompt: list[dict[str, Any]] | str | None,
    system: Any = None,
) -> str | None:
    """Extract the calling agent's self-declared name from a system prompt.

    Several coding agents announce themselves in the opening of their system
    prompt — e.g. ``"You are Claude Code, ..."`` or ``"You are Cline, ..."``.
    When that pattern is present in a system (or ``developer``) message, the
    leading token after ``"You are"`` is returned so the admin dashboard can
    label the client by its declared identity instead of the ``User-Agent``
    header. Returns ``None`` when no system prompt carries a recognizable
    opener, so callers fall back to User-Agent parsing.

    Wrapper clients (e.g. ``openClaw``/``Hermes``/``pi``) carry the opener of
    the agent they wrap, so a distinctive wrapper marker in the opening sentence
    (see ``_wrapper_client_from_first_sentence``) is matched first and reported
    as the wrapper rather than the wrapped agent. Hermes is also recognised by
    text its prompt builder emits anywhere in the prompt (see
    ``_HERMES_PROMPT_SIGNATURES``), so a user persona replacing its default
    opener does not hide it. All other agents are taken
    from the ``"You are <Name>"`` opener, so an incidental mention of an agent
    does not override a genuinely declared identity. Clients that announce
    themselves descriptively instead of by a ``"You are <Name>"`` opener — e.g.
    Codex (``"You are a coding agent running in the Codex CLI"``) — are matched
    by a phrase marker in the opening sentence only after the opener yields no
    usable name, and reported by their canonical label (``"codex"``).

    ``system`` is the optional top-level system field used by the Anthropic
    ``/v1/messages`` surface (Claude Code), where the system prompt is carried
    outside the ``messages`` list as a string or a list of text blocks. It is
    consulted only when the ``messages`` themselves yield no name.

    Guardrails: only the first token after ``"You are"`` is taken, it must look
    like a name (leading letter; letters/digits/``.-_``; at most 32 chars) and
    must not be a generic filler such as ``"a"``/``"the"``/``"your"`` or a
    common role word such as ``"helpful"`` — so a prompt like ``"You are a
    helpful assistant"`` yields ``None`` rather than ``"a"``.
    """
    if isinstance(prompt, list):
        for message in prompt:
            if not isinstance(message, dict):
                continue
            if message.get("role") not in ("system", "developer"):
                continue
            name = _agent_name_from_text(_message_text(message.get("content")))
            if name is not None:
                return name
    if system is not None:
        return _agent_name_from_text(_message_text(system))
    return None


#: How deeply nested a value :func:`strip_null_bytes` copies. A client decides
#: the nesting of what it sends, and a value nested past Python's recursion limit
#: (about 1000) makes every recursive step after this one -- ``json_safe``,
#: ``json.dumps``, Postgres' JSONB parser -- fail, so the row of a request that
#: was served and billed would never be written. No real request nests this deep.
MAX_STORED_DEPTH = 64

#: What stands in for a container nested deeper than :data:`MAX_STORED_DEPTH`.
DEPTH_ELIDED = "…"

#: A surrogate, which PostgreSQL refuses in text. A decoded string holds one only
#: unpaired: text cut inside a pair, for instance.
_SURROGATE = re.compile("[\ud800-\udfff]")

_INT32_MAX = 2**31 - 1


def clamp_int32(value: Any) -> int | None:
    """*value* as an INTEGER column takes it: held to 32 bits, None when it is no number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return max(-_INT32_MAX, min(_INT32_MAX, number))


def float_or_none(value: Any) -> float | None:
    """*value* as a FLOAT column takes it, None when it is no finite number."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _clean_string(text: str, null_byte: str = "") -> str:
    """*text* with *null_byte* for each null byte and U+FFFD for each unpaired surrogate."""
    text = text.replace("\x00", null_byte)
    if text.isascii():
        return text
    # Encoding is several times faster than searching for a surrogate, and
    # nearly every string holds none.
    try:
        text.encode()
    except UnicodeEncodeError:
        return _SURROGATE.sub("\ufffd", text)
    return text


def replace_refused_text(value: Any) -> Any:
    """A copy of *value*, with U+FFFD for each character JSONB refuses in its strings.

    For a value stored to be served back: unlike :func:`strip_null_bytes` it
    keeps the length of every string and elides nothing, whatever the nesting.
    """
    if isinstance(value, str):
        return _clean_string(value, "\ufffd")
    if isinstance(value, dict):
        return {replace_refused_text(k): replace_refused_text(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [replace_refused_text(v) for v in value]
    return value


def strip_null_bytes(value: Any, _depth: int = 0) -> Any:
    """Return a copy of *value* whose strings PostgreSQL accepts.

    Null bytes are removed and unpaired surrogates replaced by U+FFFD.
    Dict keys are cleaned too, and tuples become lists. The copy is what a row
    stores, so it also stops at :data:`MAX_STORED_DEPTH`: a container nested
    deeper is replaced by :data:`DEPTH_ELIDED`. The recursion is therefore
    bounded, whatever nesting a client sends, and so is every recursive step
    that follows on the copy.
    """
    if isinstance(value, str):
        return _clean_string(value)
    if isinstance(value, dict | list | tuple):
        if _depth >= MAX_STORED_DEPTH:
            return DEPTH_ELIDED
        if isinstance(value, dict):
            return {
                (_clean_string(k) if isinstance(k, str) else k): strip_null_bytes(v, _depth + 1)
                for k, v in value.items()
            }
        return [strip_null_bytes(v, _depth + 1) for v in value]
    return value


def sanitize_for_json(value: Any, _depth: int = 0) -> Any:
    """Fused :func:`strip_null_bytes` + :func:`json_safe` in a single pass.

    Strips null bytes, replaces unpaired surrogates with U+FFFD, caps nesting
    at :data:`MAX_STORED_DEPTH`, converts tuples to lists, and replaces
    non-finite floats with ``None`` without walking containers twice.
    """
    t = type(value)
    if t is str:
        return _clean_string(value)
    if t is float:
        return value if math.isfinite(value) else None
    if value is None or t is int or t is bool:
        return value
    if t is dict:
        if _depth >= MAX_STORED_DEPTH:
            return DEPTH_ELIDED
        return {
            (
                _clean_string(k)
                if type(k) is str
                else (k if not isinstance(k, str) else _clean_string(k))
            ): sanitize_for_json(v, _depth + 1)
            for k, v in value.items()
        }
    if t is list or t is tuple:
        if _depth >= MAX_STORED_DEPTH:
            return DEPTH_ELIDED
        return [sanitize_for_json(v, _depth + 1) for v in value]
    if isinstance(value, str):
        return _clean_string(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        if _depth >= MAX_STORED_DEPTH:
            return DEPTH_ELIDED
        return {
            (_clean_string(k) if isinstance(k, str) else k): sanitize_for_json(v, _depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        if _depth >= MAX_STORED_DEPTH:
            return DEPTH_ELIDED
        return [sanitize_for_json(v, _depth + 1) for v in value]
    return value


def command_tag_count(status: Any) -> int:
    """The rows a statement affected, from its command tag (``DELETE 3``); 0 for no such tag."""
    try:
        return int(str(status).rsplit(" ", 1)[-1])
    except ValueError:
        return 0


def coerce_json_object(value: Any) -> dict[str, Any] | None:
    """Return a JSON object from decoded JSON/JSONB values, or None for non-objects."""
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return None


def billable_output_tokens(
    *,
    prompt_tokens: float,
    completion_tokens: float,
    reasoning_tokens: float = 0.0,
    total_tokens: float | None = None,
) -> float:
    """Return output tokens to bill at the completion price.

    Providers are not consistent about whether ``completion_tokens`` already
    includes reasoning. When ``total_tokens`` proves it does, avoid charging the
    separately reported ``reasoning_tokens`` twice. When total usage is absent
    or ambiguous, preserve the historical conservative behavior and bill
    completion plus reasoning.
    """
    if reasoning_tokens <= 0:
        return completion_tokens

    if total_tokens is not None:
        prompt_plus_completion = prompt_tokens + completion_tokens
        if math.isclose(total_tokens, prompt_plus_completion, rel_tol=0.0, abs_tol=1e-9):
            return completion_tokens

        prompt_plus_completion_plus_reasoning = prompt_plus_completion + reasoning_tokens
        if math.isclose(
            total_tokens,
            prompt_plus_completion_plus_reasoning,
            rel_tol=0.0,
            abs_tol=1e-9,
        ):
            return completion_tokens + reasoning_tokens

    return completion_tokens + reasoning_tokens


def price_tokens(
    *,
    prompt_tokens: float,
    completion_tokens: float,
    reasoning_tokens: float,
    total_tokens: float | None,
    cache_read_tokens: float,
    cache_write_tokens: float,
    prompt_price: Any,
    completion_price: Any,
    cache_read_price: Any,
    cache_write_price: Any,
) -> Money:
    """Price token counts at prices per million tokens, the one billing formula.

    In the ledger's arithmetic (:meth:`serving.accounting.AccountingPolicy.number`):
    binary floats on a USD ledger, exactly as before other ledgers existed, and
    exact decimals of the configured prices on a native one, so a price far
    below a cent per token is charged as written. Token counts stay floats;
    they are integers.

    Uses OpenAI semantics: ``prompt_tokens`` is the *total* input including
    any cached portion. The cached subset is reported separately in
    ``cache_read_tokens`` / ``cache_write_tokens`` and billed at its own
    rate, so we subtract it from ``prompt_tokens`` before applying
    ``prompt_price`` to avoid double-charging. Cached tokens are only
    subtracted when a specific cache price is configured (>0); otherwise
    they fall back to being billed at the regular prompt rate so models
    that report cache tokens but lack cache-specific pricing aren't
    silently under-billed.

    Raises:
        ValueError, TypeError, ArithmeticError: A price cannot be read.
    """
    number = get_accounting_policy().number
    prompt_price = number(prompt_price)
    completion_price = number(completion_price)
    cache_read_price = number(cache_read_price)
    cache_write_price = number(cache_write_price)

    billable_prompt_tokens = prompt_tokens
    if cache_read_price > 0:
        billable_prompt_tokens -= cache_read_tokens
    if cache_write_price > 0:
        billable_prompt_tokens -= cache_write_tokens
    billable_prompt_tokens = max(billable_prompt_tokens, 0.0)

    output_tokens = billable_output_tokens(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens,
        total_tokens=total_tokens,
    )

    return (
        (number(billable_prompt_tokens) * prompt_price / 1_000_000)
        + (number(output_tokens) * completion_price / 1_000_000)
        + (number(cache_read_tokens) * cache_read_price / 1_000_000)
        + (number(cache_write_tokens) * cache_write_price / 1_000_000)
    )


def calculate_cost(
    usage: dict[str, Any] | None,
    pricing: dict[str, str] | None,
) -> Money | None:
    """Compute request cost in the supplied pricing table's currency (:func:`price_tokens`).

    None when there is no usage or pricing, or a value of either cannot be read.
    """
    if not usage or not pricing:
        return None

    try:
        # Treat every token field uniformly: an explicit ``None`` (provider
        # reported the key with no value) means "not reported" and coerces to
        # 0 for billing, exactly like an absent key, instead of raising
        # ``TypeError`` on ``float(None)``.
        prompt_raw = usage.get("prompt_tokens")
        prompt_tokens = float(prompt_raw) if prompt_raw is not None else 0.0
        completion_raw = usage.get("completion_tokens")
        completion_tokens = float(completion_raw) if completion_raw is not None else 0.0
        reasoning_raw = usage.get("reasoning_tokens")
        reasoning_tokens = float(reasoning_raw) if reasoning_raw is not None else 0.0
        total_raw = usage.get("total_tokens")
        total_tokens = float(total_raw) if total_raw is not None else None
        # ``None`` (or absent) means the provider did not report cache usage,
        # which is distinct from a reported 0. Coerce an unreported value to
        # 0 here -- there is nothing to subtract or bill -- but never let a
        # missing field be mistaken for a measured miss by callers that read
        # this usage dict for display.
        cache_read_raw = usage.get("cache_read_tokens")
        cache_write_raw = usage.get("cache_write_tokens")
        cache_read_tokens = float(cache_read_raw) if cache_read_raw is not None else 0.0
        cache_write_tokens = float(cache_write_raw) if cache_write_raw is not None else 0.0

        return price_tokens(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            reasoning_tokens=reasoning_tokens,
            total_tokens=total_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            prompt_price=pricing.get("prompt", "0"),
            completion_price=pricing.get("completion", "0"),
            # A null or empty cache price means none is set, as on the Chat path.
            cache_read_price=pricing.get("input_cache_reads") or 0,
            cache_write_price=pricing.get("input_cache_writes") or 0,
        )
    except (ValueError, TypeError, ArithmeticError):
        return None
