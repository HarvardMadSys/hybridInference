"""A prompt variant's change: the text it adds to the shadow's prompt, where each API keeps it.

A prompt variant (:class:`~serving.config.experiments.PromptVariant`) adds
text to the system prompt (``system``), to the last user message (``user``),
or to both, at the ``start`` or the ``end`` of what that part already says.
Each API keeps those parts in its own place:

============  ==========================================  ======================================
API           The system prompt                           The last user message
============  ==========================================  ======================================
chat,         the leading ``system`` or ``developer``     the last ``user`` message
completions   messages (``start``: the first one,
              ``end``: the last one), else a new first
              ``system`` message
Responses     ``instructions``                            ``input`` when it is a string, else
                                                          its last ``user`` message item
Messages      ``system``                                  the last ``user`` turn that is not
                                                          made only of ``tool_result`` blocks
============  ==========================================  ======================================

The last user message is the last one a person wrote, on every API. Answers
to tool calls are not: chat's ``tool`` messages and Responses'
``function_call_output`` items have other roles, and a Messages ``user`` turn
made only of ``tool_result`` blocks is passed over too. A run of tool calls
therefore leaves the change on the message that started it, the same in every
request of the run, as a prompt cache needs, and the next message the person
writes takes it over. A ``/v1/completions`` request is changed as the chat
request it is served as, once its prompt is one user message
(``serving.servers.routers.compat.legacy_prompt_to_chat``).

Text is joined to the added text by a blank line (:data:`SEPARATOR`), and an
empty part of the prompt becomes the added text. Content made of parts, such
as text beside an image, gets the added text as a part of its own: a ``text``
part, or ``input_text`` for Responses. In a Messages user turn, a ``start``
part goes after the turn's ``tool_result`` blocks, which must come first. A
chat request without a system prompt gets a ``system`` message, which a model
whose chat template takes no ``system`` role answers with an error, counted
against the target like any other.

:func:`change_prompt` never changes what it is given. It copies the body, and
every list and message on the way to what it changes, so the copy point can
size the shadow's prompt from the very body the user's handler reads next. A
request with no place for a change, such as one without a user message, or a
part of the prompt of a type no API takes, raises :class:`PromptNotEditable`.
Its sample is declined rather than run with half of the change.

It imports nothing from the servers, and nothing in ``routing`` or
``serving.adapters`` may import it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from serving.config.experiments import SURFACE_MESSAGES

if TYPE_CHECKING:
    from serving.config.experiments import PromptEdit, PromptVariant

#: What joins the added text to the text already there.
SEPARATOR = "\n\n"
#: The API whose system prompt is ``instructions`` and whose user message may be ``input``.
SURFACE_RESPONSES = "responses"
#: The chat roles that make up a system prompt at the start of the messages.
_SYSTEM_ROLES = frozenset({"system", "developer"})


class PromptNotEditable(ValueError):
    """A request has no place for a prompt variant's change, so its shadow would not carry it."""


def _joined(existing: str, edit: PromptEdit) -> str:
    """*existing* text with *edit*'s text added; just that text when there was none."""
    if not existing:
        return edit.text
    if edit.at == "start":
        return f"{edit.text}{SEPARATOR}{existing}"
    return f"{existing}{SEPARATOR}{edit.text}"


def _text_or_empty(value: Any, edit: PromptEdit, what: str) -> str:
    """A part of the prompt that is text, or missing, with *edit* made."""
    if value is None:
        return edit.text
    if not isinstance(value, str):
        raise PromptNotEditable(f"{what} is not text")
    return _joined(value, edit)


def _changed_content(
    content: Any, edit: PromptEdit, *, part_type: str, what: str, first: int = 0
) -> Any:
    """A message's content with *edit* made: text joined, or a list of parts with one more.

    Args:
        content: The content, text or a list of parts.
        edit: The change.
        part_type: The type of the part a list of parts gets.
        what: What the content belongs to, for the refusal.
        first: Where in a list of parts a ``start`` part goes: after the parts
            that must come first.
    """
    if isinstance(content, str):
        return _joined(content, edit)
    if isinstance(content, list):
        part = {"type": part_type, "text": edit.text}
        if edit.at == "start":
            return [*content[:first], part, *content[first:]]
        return [*content, part]
    raise PromptNotEditable(f"{what} has no text or list of parts")


def _is_message_item(item: dict[str, Any]) -> bool:
    """Whether a Responses ``input`` item is a message, not a tool call or its output."""
    return item.get("type", "message") == "message"


def _is_persons_turn(turn: dict[str, Any]) -> bool:
    """Whether a Messages ``user`` turn holds more than answers to tool calls."""
    content = turn.get("content")
    return not (
        isinstance(content, list)
        and content
        and all(isinstance(block, dict) and block.get("type") == "tool_result" for block in content)
    )


def _last_index(
    items: list[Any], role: str, counts: Callable[[dict[str, Any]], bool] | None = None
) -> int | None:
    """Where the last item with *role* is, of those *counts* takes when it is given."""
    for index in range(len(items) - 1, -1, -1):
        item = items[index]
        if not isinstance(item, dict) or item.get("role") != role:
            continue
        if counts is not None and not counts(item):
            continue
        return index
    return None


def change_messages(messages: list[Any], change: PromptVariant) -> list[Any]:
    """Chat *messages* with *change* made, as a new list; a message it changes is a copy.

    Raises:
        PromptNotEditable: The change adds to the last user message and there is
            none, or a message it changes has no text or list of parts.
    """
    out = list(messages)
    if change.user is not None:
        index = _last_index(out, "user")
        if index is None:
            raise PromptNotEditable("the request has no user message")
        message = out[index]
        out[index] = {
            **message,
            "content": _changed_content(
                message.get("content"), change.user, part_type="text", what="the user message"
            ),
        }
    if change.system is not None:
        leading = 0
        while (
            leading < len(out)
            and isinstance(out[leading], dict)
            and out[leading].get("role") in _SYSTEM_ROLES
        ):
            leading += 1
        if leading == 0:
            out.insert(0, {"role": "system", "content": change.system.text})
        else:
            index = 0 if change.system.at == "start" else leading - 1
            message = out[index]
            out[index] = {
                **message,
                "content": _changed_content(
                    message.get("content"),
                    change.system,
                    part_type="text",
                    what="the system message",
                ),
            }
    return out


def _change_responses(body: Mapping[str, Any], change: PromptVariant) -> dict[str, Any]:
    """A Responses body with *change* made: ``instructions``, and ``input``'s user message."""
    out = dict(body)
    if change.system is not None:
        out["instructions"] = _text_or_empty(
            body.get("instructions"), change.system, "instructions"
        )
    if change.user is not None:
        items = body.get("input")
        if isinstance(items, str):
            out["input"] = _joined(items, change.user)
        elif isinstance(items, list):
            index = _last_index(items, "user", _is_message_item)
            if index is None:
                raise PromptNotEditable("the request's input has no user message")
            item = items[index]
            changed = list(items)
            changed[index] = {
                **item,
                "content": _changed_content(
                    item.get("content"),
                    change.user,
                    part_type="input_text",
                    what="the user message",
                ),
            }
            out["input"] = changed
        else:
            raise PromptNotEditable("the request has no input")
    return out


def _change_anthropic(body: Mapping[str, Any], change: PromptVariant) -> dict[str, Any]:
    """A Messages body with *change* made: ``system``, and the last user turn a person wrote."""
    out = dict(body)
    if change.system is not None:
        system = body.get("system")
        if isinstance(system, list):
            out["system"] = _changed_content(
                system, change.system, part_type="text", what="the system prompt"
            )
        else:
            out["system"] = _text_or_empty(system, change.system, "the system prompt")
    if change.user is not None:
        messages = body.get("messages")
        index = (
            _last_index(messages, "user", _is_persons_turn) if isinstance(messages, list) else None
        )
        if index is None:
            raise PromptNotEditable("the request has no user turn a person wrote")
        turn = messages[index]
        content = turn.get("content")
        first = 0
        if isinstance(content, list):
            # The answers to tool calls lead a user turn; text may only follow them.
            while (
                first < len(content)
                and isinstance(content[first], dict)
                and content[first].get("type") == "tool_result"
            ):
                first += 1
        changed = list(messages)
        changed[index] = {
            **turn,
            "content": _changed_content(
                content, change.user, part_type="text", what="the user turn", first=first
            ),
        }
        out["messages"] = changed
    return out


def change_prompt(surface: str, body: Any, change: PromptVariant) -> dict[str, Any]:
    """*body*, a request to *surface*, with *change* made; *body* itself is left as it was.

    Args:
        surface: The API the request came in through. A ``completions``
            request must already be in its chat form, with ``messages``.
        body: Its decoded body.
        change: The prompt variant whose change to make.

    Returns:
        A new body, sharing with *body* everything the change leaves alone.

    Raises:
        PromptNotEditable: The request has no place for the change.
    """
    if not isinstance(body, Mapping):
        raise PromptNotEditable("the body is not a JSON object")
    if surface == SURFACE_RESPONSES:
        return _change_responses(body, change)
    if surface == SURFACE_MESSAGES:
        return _change_anthropic(body, change)
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise PromptNotEditable("the request has no messages")
    return {**body, "messages": change_messages(messages, change)}
