"""Bounded copies of what an ``api_logs`` row stores.

A request the gateway or its upstream refuses with a 4xx is not billed, yet its
row used to store the whole body: the prompt column, ``request_payload`` and the
tool definitions, every one serialized on the event loop (``strip_null_bytes``,
``json_safe``, ``json.dumps``) and then written to the database. One caller
naming a model that does not exist could make the gateway store, for free,
however much it sent. A refused request's row keeps a summary instead: the same
fields, holding at most :data:`REJECTED_LOG_MAX_CHARS` characters each, with
``metadata.payload_truncated`` set when anything was cut.

Any other row -- served, cut off by the client (499), or failed (5xx) -- keeps
the conversation it carried, which is what the request was billed for and what
the stored prompts are read for, up to :data:`LOGGED_CONTENT_MAX_CHARS`: more
text than any context window takes, so a real request is stored whole, but for
the inline media of its earlier turns, which the rows of those turns hold
(:mod:`serving.storage.repeated_media`). The rest of its body is a different
matter. The gateway ignores a field no request schema declares, so it costs
nothing to send one, and a cheap request carrying an ignored 32 MiB field used
to store all of it. Those fields now share
:data:`LOGGED_FIELDS_MAX_CHARS`: each is kept whole while they fit, smallest
first, and dropped when it does not.

The summaries are built by walking the value under a character budget, so their
cost is bounded by the budget and not by the size of what was sent. Lists keep
their head and their tail, so a conversation keeps its system prompt and its
latest turn; text cut in the middle keeps both ends, so a stored error still
reads ``Model '…' not found`` (the failed-request alerter matches that text).

The row of a batch item keeps its answer without the per-token logprobs
(:func:`without_logprobs`): the batch item stores the whole answer, and the
row's copy, held in memory until the row is written, was tens of megabytes
decoded for a long completion with ``top_logprobs``.
"""

from __future__ import annotations

import itertools
import math
from typing import TYPE_CHECKING, Any

from serving.protocols.request_limits import number_chars
from serving.storage.payload_dedup import MESSAGE_RESIDUAL_KEY, strip_duplicated_payload_keys
from serving.storage.repeated_media import omit_repeated_media

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

#: Characters of a refused request's prompt, body or tool definitions a row
#: keeps: the bound :data:`serving.observability.rejection_log.REJECTED_PROMPT_MAX_CHARS`
#: already puts on a gate rejection's prompt.
REJECTED_LOG_MAX_CHARS = 65_536

#: Longest model id a row keeps. The model a client names is free text, and an
#: unknown one is stored as sent; no real id comes anywhere near this.
LOGGED_MODEL_ID_MAX_CHARS = 256

#: Longest error text a row keeps (``format_exception_for_db`` caps upstream
#: errors at 4000 characters already).
LOGGED_ERROR_MAX_CHARS = 4096

#: Characters of a served request's conversation a row keeps: its prompt column,
#: the tool definitions, and the body fields in :data:`CONTENT_FIELDS`. About a
#: million tokens of text, so any request a model accepted is stored whole.
LOGGED_CONTENT_MAX_CHARS = 4 * 1024 * 1024

#: Characters a served request's body keeps outside its conversation: the model,
#: sampling parameters, and any other field the client sent, smallest first.
#: The same bound applies to what the body repeats of the prompt column (see
#: :func:`bound_payload_leftovers`).
LOGGED_FIELDS_MAX_CHARS = 65_536

#: The body fields that carry a request's conversation on the surfaces that log
#: the body they were sent (Messages, embeddings): the upstream reads them as
#: the input it bills. The chat surfaces read only ``messages`` and ``tools``
#: and build their row's body before they serve (:func:`served_chat_body`).
CONTENT_FIELDS = frozenset({"messages", "system", "tools", "input", "instructions", "prompt"})

#: The fields of a served body that do not share :data:`LOGGED_FIELDS_MAX_CHARS`:
#: its conversation, and what the dedup kept of each message besides the
#: prompt column, which has a bound of its own (:func:`bound_payload_leftovers`).
_UNSHARED_FIELDS = CONTENT_FIELDS | {MESSAGE_RESIDUAL_KEY}

#: Most body fields outside the conversation a row considers; a body with more
#: keeps the first ones. No request schema has a tenth of this.
_MAX_FIELDS = 256

#: Status logged for a client that disconnected mid-stream: a request that was
#: served, not refused, so its row keeps its content.
_CLIENT_DISCONNECT_STATUS = 499

#: How deep a summary follows nested containers. A decoded JSON body is at most
#: as deep as the interpreter's recursion limit; nothing a person reads needs this.
_MAX_DEPTH = 32

#: Longest dictionary key a summary keeps.
_MAX_KEY_CHARS = 256

#: How many of a body's leading fields are sorted small-first. A request body
#: has a few dozen fields at most; past this they are taken in order.
_LEADING_FIELDS = 64

#: A string this short counts as a small field (a model id, a stop sequence).
_SMALL_TEXT_CHARS = 128

_ELLIPSIS = "…"


def _is_small(value: Any) -> bool:
    if isinstance(value, str):
        return len(value) <= _SMALL_TEXT_CHARS
    if value is None or isinstance(value, bool | int | float):
        return _scalar_chars(value) <= _SMALL_TEXT_CHARS
    return False


def _scalar_chars(value: float | None) -> int:
    """The characters a number, ``true``, ``false`` or ``null`` is counted as.

    A float counts by its exponent, large or small: PostgreSQL writes a number
    it stores as JSONB out in full, ``1e300`` as 301 digits.
    """
    if value is None:
        return 4
    bits = value.bit_length() if isinstance(value, int) else abs(math.frexp(value)[1])
    return number_chars(bits)


def is_client_rejection(status_code: Any) -> bool:
    """Whether *status_code* is a refusal whose row is kept as a summary.

    Every 4xx: the gateway's own refusals (unknown model, access, modality,
    limits) and an upstream's. Not 499, which records a client that went away
    from a request that was being served.
    """
    return (
        isinstance(status_code, int)
        and 400 <= status_code < 500
        and status_code != _CLIENT_DISCONNECT_STATUS
    )


def elide_middle(text: str, max_chars: int) -> str:
    """*text* shortened to *max_chars* by dropping its middle, if it is longer."""
    if len(text) <= max_chars:
        return text
    head = (max_chars - len(_ELLIPSIS)) // 2
    tail = max_chars - len(_ELLIPSIS) - head
    return text[:head] + _ELLIPSIS + (text[-tail:] if tail > 0 else "")


class _Summary:
    """One budgeted walk over a JSON-like value."""

    def __init__(self, max_chars: int) -> None:
        self.left = max_chars
        self.cut = False

    def copy(self, node: Any, depth: int) -> Any:
        if isinstance(node, str):
            return self._text(node)
        if node is None or isinstance(node, bool | int | float):
            chars = _scalar_chars(node)
            if chars > max(self.left, 4):
                self.left = 0
                self.cut = True
                return _ELLIPSIS
            self.left -= chars
            return node
        if depth >= _MAX_DEPTH:
            self.cut = True
            self.left -= 4
            return _ELLIPSIS
        if isinstance(node, dict):
            return self._mapping(node, depth, ())
        if isinstance(node, list | tuple):
            return self._sequence(node, depth)
        # Not a JSON value (bytes, a model object): never stringify it, which
        # costs whatever its size is.
        self.cut = True
        self.left -= 16
        return f"<{type(node).__name__}>"

    def _text(self, text: str) -> str:
        cost = len(text) + 2
        if cost <= self.left:
            self.left -= cost
            return text
        keep = max(self.left - 2, 0)
        self.left = 0
        self.cut = True
        return text[:keep] + _ELLIPSIS

    def mapping(self, node: dict[Any, Any], skip_keys: tuple[str, ...]) -> dict[str, Any]:
        """A top-level dict: its small fields first, so a large one cannot crowd them out."""
        leading = list(itertools.islice(node.items(), _LEADING_FIELDS))
        small = [item for item in leading if _is_small(item[1])]
        large = [item for item in leading if not _is_small(item[1])]
        rest = itertools.islice(node.items(), _LEADING_FIELDS, None)
        return self._fields(itertools.chain(small, large, rest), 0, skip_keys)

    def _mapping(
        self, node: dict[Any, Any], depth: int, skip_keys: tuple[str, ...]
    ) -> dict[str, Any]:
        return self._fields(iter(node.items()), depth, skip_keys)

    def _fields(
        self, items: Iterator[tuple[Any, Any]], depth: int, skip_keys: tuple[str, ...]
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        self.left -= 2
        for key, value in items:
            if key in skip_keys:
                continue
            if self.left <= 0:
                self.cut = True
                break
            name = key if isinstance(key, str) else str(key)
            if len(name) > _MAX_KEY_CHARS:
                name = name[:_MAX_KEY_CHARS] + _ELLIPSIS
                self.cut = True
            self.left -= len(name) + 4
            out[name] = self.copy(value, depth + 1)
        return out

    def _sequence(self, items: list[Any] | tuple[Any, ...], depth: int) -> list[Any]:
        self.left -= 2
        if len(items) == 1:
            return [self.copy(items[0], depth + 1)] if self.left > 0 else []
        budget = self.left
        # The head gets half the budget and the tail what is left after it, so
        # a long list keeps its first and its last entries.
        self.left = budget // 2
        head: list[Any] = []
        index = 0
        while index < len(items) and self.left > 0:
            head.append(self.copy(items[index], depth + 1))
            index += 1
        self.left += budget - budget // 2
        tail: list[Any] = []
        last = len(items) - 1
        while last >= index and self.left > 0:
            tail.append(self.copy(items[last], depth + 1))
            last -= 1
        if last >= index:
            self.cut = True
        tail.reverse()
        return head + tail


def bounded_json(
    value: Any,
    max_chars: int = REJECTED_LOG_MAX_CHARS,
    *,
    skip_keys: tuple[str, ...] = (),
) -> tuple[Any, bool]:
    """Return a copy of *value* holding about *max_chars* characters, and whether it was cut.

    The copy has the shape of the original (a dict stays a dict, a messages list
    a list of messages), so the readers of the stored row need no special case.
    *skip_keys* leaves those top-level keys of a dict out; that is not a cut.
    The work done is proportional to *max_chars*, whatever the size of *value*.
    """
    summary = _Summary(max_chars)
    if isinstance(value, dict):
        copied: Any = summary.mapping(value, skip_keys)
    else:
        copied = summary.copy(value, 0)
    return copied, summary.cut


def json_size_within(value: Any, max_chars: int) -> int | None:
    """The characters *value* takes as a summary counts them, or None past *max_chars*.

    None also for a value nested deeper than a summary follows, or that is not
    a JSON value. Iterative, and it stops once the count passes *max_chars*, so
    its cost is bounded by the budget, never by the size of *value*.
    """
    left = max_chars
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, str):
            left -= len(node) + 2
        elif node is None or isinstance(node, bool | int | float):
            left -= _scalar_chars(node)
        elif depth >= _MAX_DEPTH:
            return None
        elif isinstance(node, dict):
            left -= 2
            for key, item in node.items():
                left -= (len(key) if isinstance(key, str) else _MAX_KEY_CHARS) + 4
                # Text and numbers are counted here rather than pushed: most of
                # a conversation is a list of messages of a few short fields.
                if isinstance(item, str):
                    left -= len(item) + 2
                elif item is None or isinstance(item, bool | int | float):
                    left -= _scalar_chars(item)
                else:
                    stack.append((item, depth + 1))
                if left < 0:
                    return None
        elif isinstance(node, list | tuple):
            left -= 2
            for item in node:
                if isinstance(item, str):
                    left -= len(item) + 3
                elif item is None or isinstance(item, bool | int | float):
                    left -= _scalar_chars(item) + 1
                else:
                    left -= 1
                    stack.append((item, depth + 1))
                if left < 0:
                    return None
        else:
            return None
        if left < 0:
            return None
    return max_chars - left


def bounded_value(value: Any, max_chars: int) -> tuple[Any, bool]:
    """*value* itself when it fits in *max_chars*, else its summary; and whether it was cut."""
    if json_size_within(value, max_chars) is not None:
        return value, False
    return bounded_json(value, max_chars)


def _logged_fields(
    payload: dict[Any, Any], unshared: Collection[Any] = _UNSHARED_FIELDS
) -> tuple[set[Any], bool]:
    """The fields besides *unshared* a served row keeps of *payload*; whether any is not."""
    cut = False
    sized: list[tuple[int, Any]] = []
    others = (item for item in payload.items() if item[0] not in unshared)
    for count, (key, value) in enumerate(others):
        if count >= _MAX_FIELDS:
            cut = True
            break
        name_chars = (len(key) if isinstance(key, str) else _MAX_KEY_CHARS) + 4
        size = json_size_within(value, LOGGED_FIELDS_MAX_CHARS - name_chars)
        if size is None:
            cut = True
            continue
        sized.append((size + name_chars, key))
    kept: set[Any] = set()
    left = LOGGED_FIELDS_MAX_CHARS
    for size, key in sorted(sized, key=lambda entry: entry[0]):
        if size > left:
            cut = True
            break
        left -= size
        kept.add(key)
    return kept, cut


def _conversation_fits(prompt: Any, payload: Any) -> bool:
    """Whether a row whose body holds *prompt* itself as ``messages`` keeps both whole.

    True only when the prompt column and the body's conversation are each
    within :data:`LOGGED_CONTENT_MAX_CHARS`, found by walking the messages once
    where sizing the two columns walks them twice. The body's bound is the
    tighter one: the same messages, a level deeper, beside its other fields.
    """
    if prompt is None or not isinstance(payload, dict) or payload.get("messages") is not prompt:
        return False
    size = json_size_within({"messages": prompt}, LOGGED_CONTENT_MAX_CHARS)
    if size is None:
        return False
    others = {
        key: value for key, value in payload.items() if key in CONTENT_FIELDS and key != "messages"
    }
    # Each size counts the 2 characters of the dict around it; the body has one.
    return json_size_within(others, LOGGED_CONTENT_MAX_CHARS - size + 2) is not None


def _bound_served_body(
    payload: dict[Any, Any], *, conversation_fits: bool = False
) -> tuple[dict[Any, Any], bool]:
    """A served request's body: its conversation bounded, any other field whole or dropped.

    *conversation_fits* says the conversation was already found within its bound.
    """
    content = {key: value for key, value in payload.items() if key in CONTENT_FIELDS}
    cut = False
    if content and not conversation_fits:
        content, cut = bounded_value(content, LOGGED_CONTENT_MAX_CHARS)
    if MESSAGE_RESIDUAL_KEY in payload:
        residuals, residuals_cut = bounded_value(
            payload[MESSAGE_RESIDUAL_KEY], LOGGED_FIELDS_MAX_CHARS
        )
        content[MESSAGE_RESIDUAL_KEY] = residuals
        cut = cut or residuals_cut
    kept, fields_cut = _logged_fields(payload)
    if not (cut or fields_cut):
        return payload, False
    return {
        key: content[key] if key in _UNSHARED_FIELDS else value
        for key, value in payload.items()
        if key in kept or key in content
    }, True


def served_chat_body(body: Any, *, messages: Any, tools: Any) -> tuple[Any, bool]:
    """What the row of a chat request it serves keeps of *body*; and whether anything was cut.

    For the chat surfaces, which build their row's body before they serve the
    request, so that they need not hold the decoded body while it runs, a
    stream for minutes. They read *body* only to validate it, and serve the
    validated request: its messages (*messages*), which the row's prompt
    column stores, its tools (*tools*), which its tools column stores, and
    its options. So the body leaves messages and tools out, as
    :mod:`serving.storage.payload_dedup` leaves them out when the row is
    written, and keeps what each message held besides, which the request
    schema ignored, under ``messages_extra`` held to
    :data:`LOGGED_FIELDS_MAX_CHARS`. Every other field, an option or a field
    these surfaces ignore (``system``, ``input``, ``instructions`` and
    ``prompt`` among them), is kept whole while the fields fit in
    :data:`LOGGED_FIELDS_MAX_CHARS` together, smallest first, and dropped
    when it does not. The caller marks the row ``metadata.payload_truncated``
    when anything was cut. Costs about what writing the row did: one
    comparison of the messages with *messages*, and at most a budget's walk
    per field.
    """
    if not isinstance(body, dict):
        return bounded_value(body, LOGGED_FIELDS_MAX_CHARS)
    stripped = strip_duplicated_payload_keys(body, stored_messages=messages, stored_tools=tools)
    stripped, cut = bound_payload_leftovers(
        stripped, prompt_stored=isinstance(messages, list) and bool(messages)
    )
    conversation = {key for key in ("messages", MESSAGE_RESIDUAL_KEY) if key in stripped}
    if "tools" in stripped:
        # Kept only when the tools column will not hold them: an empty or null list.
        conversation.add("tools")
        sent_tools, tools_cut = bounded_value(stripped["tools"], LOGGED_CONTENT_MAX_CHARS)
        if tools_cut:
            stripped = {**stripped, "tools": sent_tools}
            cut = True
    kept, fields_cut = _logged_fields(stripped, conversation)
    return {
        key: value for key, value in stripped.items() if key in conversation or key in kept
    }, cut or fields_cut


def _without_repeated_media(log_data: dict[str, Any]) -> dict[str, Any]:
    """*log_data* without the inline media its conversation's earlier rows hold.

    The prompt column and the body's ``messages`` change alike, so that the
    dedup still finds them equal. ``metadata.media_omitted`` counts what the
    prompt left out. *log_data* itself when there is none.
    """
    prompt = log_data.get("prompt")
    messages, omitted = omit_repeated_media(prompt)
    if not omitted:
        return log_data
    out = {
        **log_data,
        "prompt": messages,
        "metadata": {**(log_data.get("metadata") or {}), "media_omitted": omitted},
    }
    payload = out.get("request_payload")
    if isinstance(payload, dict) and "messages" in payload:
        sent = payload["messages"]
        out["request_payload"] = {
            **payload,
            "messages": messages if sent is prompt else omit_repeated_media(sent)[0],
        }
    return out


def _bound_served(log_data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    out = dict(log_data)
    cut = False
    prompt = out.get("prompt")
    payload = out.get("request_payload")
    conversation_fits = _conversation_fits(prompt, payload)
    if prompt is not None and not conversation_fits:
        out["prompt"], prompt_cut = bounded_value(prompt, LOGGED_CONTENT_MAX_CHARS)
        cut = cut or prompt_cut
    if isinstance(payload, dict):
        out["request_payload"], payload_cut = _bound_served_body(
            payload, conversation_fits=conversation_fits
        )
        cut = cut or payload_cut
    elif payload is not None:
        out["request_payload"], payload_cut = bounded_value(payload, LOGGED_CONTENT_MAX_CHARS)
        cut = cut or payload_cut
    params = out.get("params")
    if isinstance(params, dict) and params.get("tools") is not None:
        tools, tools_cut = bounded_value(params["tools"], LOGGED_CONTENT_MAX_CHARS)
        if tools_cut:
            out["params"] = {**params, "tools": tools}
            cut = True
    return out, cut


def bound_payload_leftovers(payload: Any, *, prompt_stored: bool) -> tuple[Any, bool]:
    """A stored body with what it repeats of the prompt column bounded; and whether it was cut.

    For the body :func:`serving.storage.payload_dedup.strip_duplicated_payload_keys`
    left: ``messages_extra`` holds the fields of each message the prompt column
    did not keep, which on the chat surfaces are fields the gateway ignored, and
    ``messages`` is still there when the dedup could not align it with the
    prompt column (which then holds the conversation, when *prompt_stored*).
    Each is held to :data:`LOGGED_FIELDS_MAX_CHARS`.
    """
    if not isinstance(payload, dict):
        return payload, False
    keys = [MESSAGE_RESIDUAL_KEY] + (["messages"] if prompt_stored else [])
    out = payload
    cut = False
    for key in keys:
        if key not in payload:
            continue
        value, value_cut = bounded_value(payload[key], LOGGED_FIELDS_MAX_CHARS)
        if value_cut:
            if out is payload:
                out = dict(payload)
            out[key] = value
            cut = True
    return out, cut


def bound_log_payload(log_data: dict[str, Any]) -> dict[str, Any]:
    """Return the ``LogStore.log_request`` kwargs to store for *log_data*.

    For a client rejection (:func:`is_client_rejection`), a copy whose prompt,
    request body, tool definitions, model id and error are bounded summaries.
    The body leaves out ``messages`` when the row has a prompt, which holds
    them: the convention of :mod:`serving.storage.payload_dedup`.

    For any other row, a copy without the inline media of the conversation's
    earlier turns (``metadata.media_omitted`` counts it), whose conversation is
    held to :data:`LOGGED_CONTENT_MAX_CHARS` and whose other body fields share
    :data:`LOGGED_FIELDS_MAX_CHARS`, kept whole or dropped; and *log_data*
    itself when there was no such media and nothing was over.
    ``metadata.payload_truncated`` marks a row from which anything was cut. The
    caller's dicts are not modified.
    """
    if not is_client_rejection(log_data.get("status_code")):
        log_data = _without_repeated_media(log_data)
        out, cut = _bound_served(log_data)
        if not cut:
            return log_data
        out["metadata"] = {**(out.get("metadata") or {}), "payload_truncated": True}
        return out
    out = dict(log_data)
    cut = False
    prompt = out.get("prompt")
    if prompt is not None:
        out["prompt"], prompt_cut = bounded_json(prompt)
        cut = cut or prompt_cut
    payload = out.get("request_payload")
    if payload is not None:
        skip = ("messages",) if prompt else ()
        out["request_payload"], payload_cut = bounded_json(payload, skip_keys=skip)
        cut = cut or payload_cut
    params = out.get("params")
    if isinstance(params, dict) and params.get("tools") is not None:
        tools, tools_cut = bounded_json(params["tools"])
        out["params"] = {**params, "tools": tools}
        cut = cut or tools_cut
    for field, limit in (
        ("model_id", LOGGED_MODEL_ID_MAX_CHARS),
        ("error", LOGGED_ERROR_MAX_CHARS),
    ):
        text = out.get(field)
        if isinstance(text, str) and len(text) > limit:
            out[field] = elide_middle(text, limit)
            cut = True
    if cut:
        out["metadata"] = {**(out.get("metadata") or {}), "payload_truncated": True}
    return out


def without_logprobs(response: Any) -> Any:
    """*response*, a chat completion, with a marker for each choice's ``logprobs``.

    For the row of a batch item, whose batch item stores the whole answer. A
    choice's logprobs become ``{"omitted": "logprobs", "tokens": n}``, *n* the
    number of tokens they were given for (``"tokens"`` only when ``content`` is
    a list). The response and its choices are copied shallowly, and only when a
    choice has logprobs; the logprobs themselves are neither copied nor walked,
    so the row holds no reference to them. Anything else is returned as it is.
    """
    if not isinstance(response, dict):
        return response
    choices = response.get("choices")
    if not isinstance(choices, list) or not any(_has_logprobs(choice) for choice in choices):
        return response
    return {**response, "choices": [_choice_without_logprobs(choice) for choice in choices]}


def _has_logprobs(choice: Any) -> bool:
    return isinstance(choice, dict) and choice.get("logprobs") is not None


def _choice_without_logprobs(choice: Any) -> Any:
    if not _has_logprobs(choice):
        return choice
    logprobs = choice["logprobs"]
    marker: dict[str, Any] = {"omitted": "logprobs"}
    content = logprobs.get("content") if isinstance(logprobs, dict) else None
    if isinstance(content, list):
        marker["tokens"] = len(content)
    return {**choice, "logprobs": marker}
