"""Which sampled requests a mirror test may copy.

A test's filters (``serving.config.traffic_mirrors.MirrorFilters``) leave out
requests by role, account, project, organization, research consent, stream
mode, source and prompt length. A request a filter leaves out is not a sample
at all: it gets no row.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from serving.config.traffic_mirrors import MirrorFilters

#: A request of no known role: the least privileged one, never "unrestricted".
DEFAULT_ROLE = "free"


@dataclass(frozen=True, slots=True)
class RequestFeatures:
    """What the filters read about one request."""

    role: str
    user_id: str | None
    project_id: str | None
    organization_id: str | None
    #: When the account consented to research use, if it has.
    research_consent_at: datetime | None
    #: When the request arrived, which a consent must not postdate.
    received_at: datetime
    stream: bool
    #: ``interactive`` or ``batch``.
    source: str
    prompt_chars: int


def rejection(filters: MirrorFilters, features: RequestFeatures) -> str | None:
    """Which filter leaves the request out, or None when every filter lets it through."""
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
        features.research_consent_at is None or features.research_consent_at > features.received_at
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


def prompt_chars(messages: Iterable[Any]) -> int:
    """How many characters of text the messages carry, as a cheap measure of the prompt.

    String content and the text of content parts count; images, audio and tool
    call arguments do not.
    """
    total = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total += len(part["text"])
    return total
