"""OpenCode Go adapter: OpenAICompatAdapter plus the headers Go asks its clients for."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any
from urllib.parse import urlsplit

from .openai_compat import OpenAICompatAdapter

#: Go asks each client to name itself rather than an HTTP library.
OPENCODE_GO_USER_AGENT = "hybridinference/1.0"
#: Go requires a session id that stays the same for a whole conversation.
OPENCODE_SESSION_HEADER = "x-opencode-session"
_OPENCODE_HOST = "opencode.ai"


def is_opencode_url(base_url: str | None) -> bool:
    """Whether *base_url* is OpenCode's own API, whatever the provider is called.

    An administrator can add Go as a custom provider too, and OpenCode refuses
    a request without its headers there just the same.
    """
    try:
        return urlsplit((base_url or "").strip()).hostname == _OPENCODE_HOST
    except ValueError:  # not a URL
        return False


def opencode_session(messages: list[dict[str, Any]]) -> str:
    """Return the session id to send upstream for one request's conversation.

    It comes from the session the client declared or, without one, from the
    conversation's opening, which later turns repeat. The caller
    is part of it, so two callers never share a session, and only a digest is
    sent: neither the client's own id nor the caller's identity leaves the
    gateway. A request that has neither gets an id of its own.
    """
    # Imported here: both packages import the adapters.
    from routing.prefill_load import conversation_fingerprint
    from serving.utils import context as req_ctx

    ctx = req_ctx.get()
    if declared := ctx.get(req_ctx.CLIENT_SESSION):
        conversation = f"declared:{declared}"
    elif opening := conversation_fingerprint(messages):
        conversation = f"opening:{opening}"
    else:
        return f"ses_{uuid.uuid4().hex}"
    caller = ctx.get("affinity_key") or ""
    digest = hashlib.blake2b(f"{caller}\x00{conversation}".encode(), digest_size=16)
    return f"ses_{digest.hexdigest()}"


class OpenCodeGoAdapter(OpenAICompatAdapter):
    """OpenAI-compatible adapter for an OpenCode Go subscription.

    Go is OpenCode's subscription, called with an API key at
    ``https://opencode.ai/inference/go/openai/v1``. The wire format is Chat
    Completions; what differs is that Go requires ``x-opencode-session`` and
    asks for a user agent that names the client.
    """

    def _build_headers(self, api_key_override: str | None = None) -> dict[str, str]:
        headers = super()._build_headers(api_key_override=api_key_override)
        # A User-Agent the route's own ``extra_headers`` set stays.
        if not any(name.lower() == "user-agent" for name in headers):
            headers["User-Agent"] = OPENCODE_GO_USER_AGENT
        return headers

    def _request_headers(self, messages: list[dict[str, Any]]) -> dict[str, str]:
        return {OPENCODE_SESSION_HEADER: opencode_session(messages)}
