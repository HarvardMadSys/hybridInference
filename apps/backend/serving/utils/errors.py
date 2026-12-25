"""Small, low-cardinality error categorization helpers."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException

if TYPE_CHECKING:
    from pydantic import ValidationError

_CATEGORIES: dict[str, tuple[str, ...]] = {
    "timeout": ("TimeoutError", "ReadTimeout", "WriteTimeout", "timed out"),
    "rate_limited": ("429", "RateLimit", "TooManyRequests"),
    "network": ("ConnectionError", "ConnectError", "DNSError", "Connection reset"),
    "server_error": ("500", "502", "503", "504", "InternalServerError"),
    "validation": ("ValidationError",),
}


def categorize_exception(exc: BaseException) -> str:
    """Map an exception to a coarse error category.

    Returns one of: timeout|rate_limited|network|server_error|validation|unknown
    """
    if isinstance(exc, HTTPException):
        # Of an HTTP error only the status counts as a number. Its message can
        # hold any other: a limit, a model's name, the digits of a request id.
        s = f"{exc.status_code}: {re.sub('[0-9]+', ' ', str(exc.detail))}"
    else:
        s = f"{type(exc).__name__}: {exc}"
    ls = s.lower()
    for cat, needles in _CATEGORIES.items():
        for needle in needles:
            if needle.lower() in ls:
                return cat
    return "unknown"


#: The statuses with which an upstream refuses a request for the request's own
#: fault: malformed (400), too large (413), or unprocessable (422). Not 401,
#: 402, 403 or 404: from an upstream those reject the gateway's own key,
#: account or configured model id, an outage for every caller. Not 408 or 429:
#: the service could not take the request now. Both are the operator's to see.
_CALLER_ERROR_STATUSES = frozenset({400, 413, 422})


def is_caller_error_status(status_code: int) -> bool:
    """Whether an upstream's error status says the request was at fault, not the gateway."""
    return status_code in _CALLER_ERROR_STATUSES


# The value group deliberately consumes an optional ``Bearer `` prefix. Without
# it, ``Authorization: Bearer <token>`` redacted only the word "Bearer" -- the
# value pattern stops at whitespace -- and left the credential itself in the
# text, where it was written to api_logs.error verbatim. _BEARER_RE could not
# recover it either, because the word it keys on had just been replaced.
_SECRET_RE = re.compile(
    r'(?i)("?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|authorization)"?'
    r'\s*[:=]\s*)("?)(?:bearer\s+)?[^"\s,}]+("?)'
)
_BEARER_RE = re.compile(r"(?i)bearer\s+[a-z0-9._~+/=-]+")

#: What :func:`format_exception_for_db` ends an error it cut with. The cut falls
#: where the length does, inside a word as readily as between two, so a reader
#: that scrubs the error reads its end as cut
#: (``serving.exceptions.user_safe_error_for_log``). Stored rows carry it, so it
#: does not change.
TRUNCATED_SUFFIX = "...[truncated]"


def format_exception_for_db(exc: BaseException, max_len: int = 4000) -> str:
    """Return capped, secret-redacted operator-facing error text for api_logs.error.

    Operators keep full provider context (status, message, URL, upstream body);
    only credentials are redacted. The user-facing endpoints scrub provider
    identity separately at read time. The upstream response body, when present,
    is appended so the actual provider error survives into the log. Text longer
    than *max_len* is cut to that length, ending in :data:`TRUNCATED_SUFFIX`.

    The exception class name is always prefixed. It used to appear only when
    ``str(exc)`` was empty, so a message-less exception stayed identifiable but
    an unattributable one did not: an ``IndexError`` from inside the router
    recorded the bare string "list index out of range" -- no type, no module, no
    frame -- and an operator grepping production for it found nothing. Rows
    written directly by a handler (the ``Model '<id>' not found`` 404s, which
    never pass through here) keep their exact text, so the alerter's exclusion
    patterns are unaffected.
    """
    exc_text = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    upstream_body = getattr(exc, "error_body", None)
    if upstream_body is None:
        value = exc_text
    else:
        body_text = upstream_body if isinstance(upstream_body, str) else str(upstream_body)
        value = f"{exc_text} | upstream_body={body_text}"

    value = _SECRET_RE.sub(r"\1\2[REDACTED]\3", value)
    value = _BEARER_RE.sub("Bearer [REDACTED]", value)
    if len(value) > max_len:
        return value[: max_len - len(TRUNCATED_SUFFIX)] + TRUNCATED_SUFFIX
    return value


#: Longest text an error message spends naming a value a client sent
#: (:func:`echoed_value`): more than any level, tool type or beta name.
ECHOED_VALUE_MAX_CHARS = 64


def echoed_value(value: Any, max_chars: int = ECHOED_VALUE_MAX_CHARS) -> str:
    """Return ``repr(value)`` for an error message, cut to *max_chars* characters.

    A refusal names the value it refuses, so the caller can find it in their
    request. The value is the caller's and can be as long as the request: a
    ``reasoning_effort`` of 16,000 spaces came back whole in the message, which
    the request's row stores and the console scrubs again each time it shows
    the row. A longer rendering ends in ``…`` where it was cut, and no more of
    *value* is read than is shown.
    """
    shown = _repr_head(value, max_chars + 1)
    if len(shown) <= max_chars:
        return shown
    return shown[: max_chars - 1] + "…"


def _repr_head(value: Any, limit: int) -> str:
    """Return ``repr(value)``, or a start of it at least *limit* characters long.

    A text is cut before it is quoted, and a list or a dict stops at the item
    that reaches *limit*, so the cost depends on *limit*, not on *value*.
    """
    if isinstance(value, str):
        return repr(value[: max(limit, 0)])
    if not isinstance(value, list | dict):
        return repr(value)
    pairs = isinstance(value, dict)
    shown = "{" if pairs else "["
    for item in value.items() if pairs else value:
        if len(shown) >= limit:
            return shown
        if len(shown) > 1:
            shown += ", "
        if pairs:
            key, item = item
            shown += _repr_head(key, limit - len(shown)) + ": "
        shown += _repr_head(item, limit - len(shown))
    return shown + ("}" if pairs else "]")


def _input_location(data: Any, loc: tuple[Any, ...], *, missing: bool) -> str:
    """The parts of *loc* that address *data*, field names and list positions, dot-joined.

    Pydantic also puts the member of a union in ``loc``: ``"stop": 5`` fails at
    ``stop.str`` and ``stop.list[str]``. Those parts address nothing in the
    input and are left out. The last part of a ``missing`` error names the field
    the input lacks, so it is kept.
    """
    parts: list[str] = []
    current = data
    for index, part in enumerate(loc):
        if (isinstance(current, dict) and part in current) or (
            isinstance(current, list) and isinstance(part, int) and 0 <= part < len(current)
        ):
            current = current[part]
        elif not (missing and index == len(loc) - 1):
            continue
        parts.append(str(part))
    return ".".join(parts)


def _either(messages: list[str]) -> str:
    """One sentence for a union's alternatives: ``Input should be a valid string or list``."""
    if len(messages) == 1:
        return messages[0]
    words = [message.split(" ") for message in messages]
    shared = 0
    while (
        all(len(each) > shared + 1 for each in words) and len({each[shared] for each in words}) == 1
    ):
        shared += 1
    if shared == 0:
        return "; ".join(messages)
    rest = " or ".join(" ".join(each[shared:]) for each in words)
    return f"{' '.join(words[0][:shared])} {rest}"


#: How many of a validation's errors :func:`summarize_validation_error` reads. A
#: body can fail once per element it holds, a list of messages each with a few
#: errors, and the summary names one problem: reading where each error is cost
#: some 4 microseconds an error, half a second for a body of 1.6 MB.
_MAX_SUMMARIZED_ERRORS = 64


def summarize_validation_error(exc: ValidationError, data: Any) -> str:
    """Name the first problem in *data* that *exc* reports and where it is, never the input.

    ``messages.0.role: Input should be 'system', 'developer', 'user', 'assistant'
    or 'tool'``, with ``(and 2 more)`` when other places have problems too: enough
    for a client to find what to fix. Only the first
    :data:`_MAX_SUMMARIZED_ERRORS` errors are read, and past them the count is
    ``(and more)``. A union's alternatives become one problem at the field
    (``stop: Input should be a valid string or list``). *data* is the input that
    was validated; it is only used to tell field names from union members. Chat
    completion 400s and batch item refusals both use it.
    """
    errors = exc.errors(include_url=False, include_input=False, include_context=False)
    if not errors:
        return "invalid value"
    problems: dict[str, list[str]] = {}
    for error in errors[:_MAX_SUMMARIZED_ERRORS]:
        where = _input_location(
            data, tuple(error.get("loc", ())), missing=error.get("type") == "missing"
        )
        message = str(error.get("msg") or "invalid value").removeprefix("Value error, ")
        messages = problems.setdefault(where, [])
        if message not in messages:
            messages.append(message)
    where, messages = next(iter(problems.items()))
    message = _either(messages)
    text = f"{where}: {message}" if where else message
    if len(errors) > _MAX_SUMMARIZED_ERRORS:
        text += " (and more)"
    elif len(problems) > 1:
        text += f" (and {len(problems) - 1} more)"
    return text


__all__ = [
    "ECHOED_VALUE_MAX_CHARS",
    "TRUNCATED_SUFFIX",
    "categorize_exception",
    "echoed_value",
    "format_exception_for_db",
    "summarize_validation_error",
]
