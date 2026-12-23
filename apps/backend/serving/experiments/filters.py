"""Which sampled requests an experiment may run in shadow.

An experiment's filters (``serving.config.experiments.ExperimentFilters``)
leave out requests by API, role, account, project, organization, research
consent, stream mode, source and prompt length. A request a filter leaves out
is not a sample at all: it gets no row.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter, ValidationError

from serving.auth import research_consent

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from serving.config.experiments import ExperimentFilters

#: A request of no known role: the least privileged one, never "unrestricted".
DEFAULT_ROLE = "free"

#: How the request schemas read ``stream`` (``ChatCompletionRequest.stream``).
_STREAM_FLAG: TypeAdapter[bool | None] = TypeAdapter(bool | None)


def requested_stream(value: Any) -> bool:
    """Whether a body's ``stream`` asks for a stream, read as the request schemas read it.

    ``"false"`` and ``"0"`` are false, as the schema reads them; a value the
    schema refuses asks for nothing, since the request is refused anyway.
    """
    try:
        return bool(_STREAM_FLAG.validate_python(value))
    except ValidationError:
        return False


@dataclass(frozen=True, slots=True)
class RequestFeatures:
    """What the filters read about one request."""

    #: The API the request came in through (``serving.config.experiments.SURFACES``).
    surface: str
    role: str
    user_id: str | None
    project_id: str | None
    organization_id: str | None
    #: When the account consented to research use, if it has.
    research_consent_at: datetime | None
    #: When the request arrived, which a consent must not postdate.
    received_at: datetime
    #: Whether the client asked for a stream.
    stream: bool
    #: ``interactive`` or ``batch``.
    source: str
    prompt_chars: int


def rejection(filters: ExperimentFilters, features: RequestFeatures) -> str | None:
    """Which filter leaves the request out, or None when every filter lets it through."""
    if features.surface not in filters.surfaces:
        return "surface"
    if filters.include_roles and features.role not in filters.include_roles:
        return "role"
    if features.role in filters.exclude_roles:
        return "role"
    if features.user_id is not None and features.user_id in filters.exclude_users:
        return "user"
    if features.project_id is not None and features.project_id in filters.exclude_projects:
        return "project"
    if (
        features.organization_id is not None
        and features.organization_id in filters.exclude_organizations
    ):
        return "organization"
    if filters.research_consent_only and (
        not features.user_id
        or not research_consent.eligible(features.research_consent_at, features.received_at)
    ):
        return "research_consent"
    if filters.stream == "stream" and not features.stream:
        return "stream"
    if filters.stream == "non_stream" and features.stream:
        return "stream"
    if filters.source != "any" and filters.source != features.source:
        return "source"
    if filters.max_prompt_chars is not None and features.prompt_chars > filters.max_prompt_chars:
        return "prompt_chars"
    return None


def _text_chars(content: Any) -> int:
    """The characters of text in one message's or input item's content."""
    if isinstance(content, str):
        return len(content)
    total = 0
    if isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                total += len(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                total += len(part["text"])
    return total


def message_chars(messages: Iterable[Any]) -> int:
    """How many characters of text chat messages carry, as a cheap measure of the prompt.

    String content and the text of content parts count; images, audio and tool
    call arguments do not.
    """
    return sum(_text_chars(m.get("content")) for m in messages if isinstance(m, dict))


def prompt_chars(surface: str, body: dict[str, Any]) -> int:
    """How many characters of text a request's prompt carries, read from its body.

    ``chat`` reads the messages; ``completions`` the messages of ``/completion``
    or the prompt of ``/v1/completions``; ``responses`` the instructions and
    the input, without the history a ``previous_response_id`` names, which is
    not read before the request runs; ``messages`` the system prompt and the
    messages.
    """
    if surface == "responses":
        total = _text_chars(body.get("instructions"))
        items = body.get("input")
        if isinstance(items, str):
            return total + len(items)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    total += _text_chars(item.get("content"))
                    if isinstance(item.get("text"), str):
                        total += len(item["text"])
        return total
    messages = body.get("messages")
    if surface == "messages":
        # Anthropic keeps the system prompt beside the messages: a string, or text blocks.
        total = _text_chars(body.get("system"))
        return total + (message_chars(messages) if isinstance(messages, list) else 0)
    if isinstance(messages, list):
        return message_chars(messages)
    return _text_chars(body.get("prompt"))
