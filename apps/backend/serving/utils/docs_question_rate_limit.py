"""Limit on the docs assistant's questions from callers who are not signed in.

Each such question is embedded and answered on the assistant's own account, so
one address may ask one every :data:`QUESTION_INTERVAL_SECONDS`. The time of
each address's last question is kept in process memory, like the login limits,
and dropped once it no longer holds anything back.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from serving.utils.request_ip import normalize_ip_bucket

if TYPE_CHECKING:
    from serving.utils.request_ip import ClientIpInfo

#: How long one address waits between questions.
QUESTION_INTERVAL_SECONDS = 4.0

_SWEEP_EVERY = 1024
#: Clients whose address could not be resolved share this one bucket.
_UNRESOLVED = "unresolved"

_last_question: dict[str, float] = {}
_calls = 0


def _now() -> float:
    return time.monotonic()


def question_bucket(client: ClientIpInfo) -> str:
    """The key *client* is counted under: its IPv4 address or its IPv6 /64."""
    return normalize_ip_bucket(client.client_ip) if client.resolved else _UNRESOLVED


def seconds_until_next_question(bucket: str) -> float:
    """Count a question from *bucket* and return 0, or the wait when it is too soon.

    A refused question is not counted, so a client that keeps trying is let
    through as soon as the interval since its last answered one has passed.
    Nothing here awaits, so two questions arriving together cannot both pass.
    """
    global _calls
    now = _now()
    _calls += 1
    if _calls % _SWEEP_EVERY == 0:
        cutoff = now - QUESTION_INTERVAL_SECONDS
        for stale in [key for key, asked in _last_question.items() if asked <= cutoff]:
            del _last_question[stale]
    asked = _last_question.get(bucket)
    if asked is not None and now - asked < QUESTION_INTERVAL_SECONDS:
        return QUESTION_INTERVAL_SECONDS - (now - asked)
    _last_question[bucket] = now
    return 0.0


def reset_docs_question_rate_limit_state() -> None:
    """Forget every address's last question (tests)."""
    global _calls
    _last_question.clear()
    _calls = 0
