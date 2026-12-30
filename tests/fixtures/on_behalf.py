"""A request the docs assistant makes on a signed-in user's behalf, as ``verify_api_key`` sees it.

The gateway takes ``X-On-Behalf-Of`` only on the routes of
:data:`serving.auth.on_behalf.ROUTES`, and only with the assertion it signed for that
user, that route and the model the request's body names, in
:data:`serving.auth.on_behalf.ASSERTION_HEADER`. :func:`on_behalf_request` is such a
request: a spec'd mock whose JSON body names *model* and whose headers carry the
assertion. Minting one needs an ``API_KEY_SECRET``, as hashing the key does.

:func:`forged_assertion` and :func:`with_claims` are what someone without that
secret can send: an assertion of the right shape signed with another key, and
the gateway's own assertion with its claims changed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from fastapi import Request
from starlette.datastructures import Headers

from serving.auth import on_behalf

#: The model the docs assistant asks for in these requests.
MODEL = "docs-chat"
#: The route its answers are generated on.
CHAT_PATH = "/v1/chat/completions"


def assertion_for(user_id: str, *, path: str = CHAT_PATH, model: str = MODEL) -> str:
    """The assertion the gateway signs for *user_id* on *path* with *model*."""
    return on_behalf.mint_assertion(user_id, on_behalf.ROUTES[path], model)


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _claims(assertion: str) -> dict[str, Any]:
    encoded = assertion.partition(".")[0]
    return json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))


def forged_assertion(user_id: str, *, path: str = CHAT_PATH, model: str = MODEL) -> str:
    """An assertion shaped like the gateway's for *user_id*, signed with a key that is not its own."""
    claims = json.dumps(
        {"e": int(time.time()) + 30, "m": model, "r": on_behalf.ROUTES[path], "u": user_id},
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    signature = hmac.new(b"not-this-gateways-key", claims, hashlib.sha256).digest()
    return f"{_encode(claims)}.{_encode(signature)}"


def with_claims(assertion: str, **changes: Any) -> str:
    """*assertion* with its claims changed (``u``, ``r``, ``m``, ``e``) and its signature kept."""
    claims = json.dumps(
        {**_claims(assertion), **changes}, separators=(",", ":"), sort_keys=True
    ).encode()
    return f"{_encode(claims)}.{assertion.partition('.')[2]}"


def on_behalf_request(
    user_id: str | None = None,
    *,
    method: str = "POST",
    path: str = CHAT_PATH,
    model: str = MODEL,
    assertion: str | None = None,
    headers: dict[str, str] | None = None,
) -> MagicMock:
    """A *method* request to *path* whose JSON body names *model*.

    It carries *assertion*, or, given *user_id*, the gateway's own assertion
    for that user, *path* and *model*; else none. *headers* are any others it
    carries.
    """
    if assertion is None and user_id is not None:
        assertion = assertion_for(user_id, path=path, model=model)
    request = MagicMock(spec=Request)
    request.method = method
    request.url.path = path
    request.headers = Headers(
        {**(headers or {}), **({on_behalf.ASSERTION_HEADER: assertion} if assertion else {})}
    )
    request.body = AsyncMock(return_value=json.dumps({"model": model}).encode())
    return request
