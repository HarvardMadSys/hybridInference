"""What an admin is told when a request to an upstream they named fails.

Admin probes reach whatever an administrator typed: a provider being added
(``POST /admin/provider-definitions/verify``) or a route being saved
(``_verify_provider_route``). A failed answer can therefore come from a service
that is not an inference API at all -- an internal dashboard, a metadata-like
agent, a proxy's error page -- and the client library's connection errors name
the resolved address and the operating system's error. Neither is shown: only
the message an API puts in its error envelope, and the kind of failure.
"""

from __future__ import annotations

import errno
import json
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:
    from collections.abc import Iterable

#: Longest quoted message.
MAX_MESSAGE_CHARS = 160
#: How much of a failed answer is read to look for an error message.
MAX_ERROR_BODY_BYTES = 16 * 1024


def one_line(value: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    """*value* on one line, without NULs, at most *limit* characters."""
    text = " ".join(value.replace("\x00", "").split())
    return text[:limit] if text else ""


#: The shortest provider key :func:`mask_provider_key` shows its first 8
#: characters of. A key typed for a GPU server's ``--api-key`` may be short: a
#: 16-character one shown as its first 8 and last 4 left 4 to guess.
MASK_PREFIX_MIN_KEY_LENGTH = 32
#: The shortest provider key :func:`mask_provider_key` shows its last 4 of.
MASK_TAIL_MIN_KEY_LENGTH = 16


def mask_provider_key(api_key: str) -> str:
    """An upstream provider key as Admin shows it and its rows and audit record it.

    Its first 8 and last 4 characters when it has at least
    :data:`MASK_PREFIX_MIN_KEY_LENGTH`; its last 4 alone, so that keys can be
    told apart, when it has at least :data:`MASK_TAIL_MIN_KEY_LENGTH`; otherwise
    ``***configured***``. At least 12 characters stay hidden.
    """
    if len(api_key) >= MASK_PREFIX_MIN_KEY_LENGTH:
        return f"{api_key[:8]}...{api_key[-4:]}"
    if len(api_key) >= MASK_TAIL_MIN_KEY_LENGTH:
        return f"...{api_key[-4:]}"
    return "***configured***"


def mask_secrets(text: str, secrets: Iterable[str | None]) -> str:
    """*text* with every non-empty secret in *secrets* replaced by ``***``, longest first.

    Longest first, so a key that contains another is masked whole.
    """
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


def error_message(
    raw: bytes | str | None,
    *,
    secret: str | None = None,
    secrets: Iterable[str | None] = (),
) -> str:
    """The message of an API's error answer, or "" for any other body.

    Recognized: ``{"error": {"message": ...}}`` (OpenAI, Anthropic, Gemini),
    ``{"error": "..."}`` (Ollama) and vLLM's older ``{"object": "error",
    "message": ...}``. *secret*, the key the request carried, and *secrets*,
    every key it could have carried, are masked should the upstream echo one.
    A body nested deeper than the JSON parser goes is any other body.
    """
    if not raw:
        return ""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    try:
        body = json.loads(text)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return ""
    if not isinstance(body, dict):
        return ""
    message: Any = None
    error = body.get("error")
    if isinstance(error, dict):
        message = error.get("message")
    elif isinstance(error, str):
        message = error
    elif body.get("object") == "error":
        message = body.get("message")
    if not isinstance(message, str):
        return ""
    return one_line(mask_secrets(message, [secret, *secrets]))


def connection_failure(exc: aiohttp.ClientError, *, prefix: str) -> str:
    """What a request that could not complete says, without the client library's text."""
    if isinstance(exc, aiohttp.ClientConnectorCertificateError | aiohttp.ClientSSLError):
        return f"{prefix}: the provider's TLS certificate could not be verified."
    if isinstance(exc, aiohttp.ClientConnectorError):
        if getattr(exc.os_error, "errno", None) == errno.EACCES:
            return (
                f"{prefix}: this deployment does not allow connections to the provider's address."
            )
        return f"{prefix}: could not connect to the provider."
    return f"{prefix} ({type(exc).__name__})."
