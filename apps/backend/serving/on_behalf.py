"""Requests the gateway makes on a signed-in user's behalf (``X-On-Behalf-Of``).

The docs assistant (:mod:`serving.servers.routers.rag`) answers a user by calling
this gateway's own ``/v1/embeddings`` and ``/v1/chat/completions`` over HTTP with
``RAG_API_KEY``, so its calls are admitted, logged and billed like any request.
Each call names the user it is made for in ``X-On-Behalf-Of``, so that user is
charged rather than the account behind the key. It also carries, in
:data:`ASSERTION_HEADER`, the gateway's own assertion of that call
(:func:`mint_assertion`): that user, the route, the model and an expiry a minute
away, signed with a key derived from ``API_KEY_SECRET``.

:func:`serving.servers.auth.verify_api_key` honours the header only when:

* the route is one of :data:`ROUTES`, called with POST. On any other route a
  request that carries the header is refused with 400;
* the request presents ``RAG_API_KEY``. From any other key the header is
  ignored, and the request is the caller's own;
* the assertion is this gateway's, for that user and that route, and has not
  expired (:func:`asserted_model`), and the body names the model it asserts.
  Otherwise the request is refused with 403. The assertion is checked from the
  header alone, so a request whose assertion fails is refused before its body
  is read.

So ``RAG_API_KEY`` alone acts for nobody: whoever holds it, the account that
can show it again in the console included, makes requests as that account and
no other.

A request made on a user's behalf is the user's in cost, quotas, concurrency,
model access and the request log, with two limits. Its role is the lower of the
user's and that of the account behind the key, and never admin
(:func:`capped_role`), so it reaches no model the key's own account could not
and its ``X-Route-Pin`` is ignored. It also carries :data:`ON_BEHALF_KEY_ID`, so
its ``X-Probe`` marker is never honoured (:mod:`serving.utils.synthetic_probe`)
and its request-log rows are always written.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import TYPE_CHECKING, Any

from serving.config.settings import ROLE_RANK, get_settings

if TYPE_CHECKING:
    from collections.abc import Mapping

#: The routes a request may name another account on, by path, and the name an
#: assertion binds each by: what the docs assistant appends to
#: ``RAG_API_BASE_URL``. An allowlist, as the agent-token paths are
#: (serving/servers/auth.py): a route added later refuses the header until
#: someone decides it should take it.
ROUTES: dict[str, str] = {
    "/v1/chat/completions": "chat/completions",
    "/v1/embeddings": "embeddings",
}

#: The header that carries the gateway's assertion of one request.
ASSERTION_HEADER = "X-On-Behalf-Of-Assertion"

#: Set on the user context of a request made on a user's behalf, to the
#: ``api_keys.id`` of the key that made it; absent from every other context.
ON_BEHALF_KEY_ID = "on_behalf_key_id"

#: How long an assertion holds. The docs assistant sends the call it asserts at
#: once, and the gateway checks the assertion when the call arrives.
ASSERTION_TTL_S = 60
#: How much later than this process's clock another process may have set an
#: expiry, when the call reaches a gateway on another host.
_CLOCK_SKEW_S = 30

_SIGNING_CONTEXT = b"on-behalf-of-assertion:v1"


def route_name(method: str, path: str) -> str | None:
    """Return the name a request to *path* is asserted by, or None for a route that takes none."""
    if method != "POST":
        return None
    return ROUTES.get(path.rstrip("/"))


def _signing_key() -> bytes:
    """Derive the key assertions are signed with.

    A context of its own, as the grant tokens have (serving/grants.py): a
    signature over one is meaningless as the other, though both derive from
    the same secret.
    """
    secret = get_settings().api_key_secret.encode()
    if not secret:
        raise ValueError("API_KEY_SECRET must be set to assert a request on a user's behalf")
    return hashlib.sha256(_SIGNING_CONTEXT + secret).digest()


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def mint_assertion(user_id: str, route: str, model: str, *, now: float | None = None) -> str:
    """Assert one request the gateway makes on *user_id*'s behalf.

    Args:
        user_id: The account the request is made for.
        route: The route's name in :data:`ROUTES`.
        model: The model the request's body names.
        now: The time to count the expiry from; the current time by default.

    Returns:
        The value of :data:`ASSERTION_HEADER`: the claims and their signature.

    Raises:
        ValueError: ``API_KEY_SECRET`` is not set.
    """
    expires = int(time.time() if now is None else now) + ASSERTION_TTL_S
    claims = json.dumps(
        {"e": expires, "m": model, "r": route, "u": user_id},
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    signature = hmac.new(_signing_key(), claims, hashlib.sha256).digest()
    return f"{_b64encode(claims)}.{_b64encode(signature)}"


def asserted_model(
    assertion: Any, *, user_id: str, route: str, now: float | None = None
) -> str | None:
    """Return the model *assertion* lets a request for *user_id* on *route* name.

    None unless *assertion* is this gateway's (:func:`mint_assertion`), for that
    user and that route, and has not expired. Reads only the assertion, never
    the request's body: the caller compares the model its body names. Never
    raises.
    """
    if not isinstance(assertion, str) or not assertion.isascii():
        return None
    encoded_claims, _, encoded_signature = assertion.partition(".")
    try:
        claims = _b64decode(encoded_claims)
        signature = _b64decode(encoded_signature)
        expected = hmac.new(_signing_key(), claims, hashlib.sha256).digest()
    except ValueError:  # undecodable, or no API_KEY_SECRET to check it with
        return None
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        fields = json.loads(claims)
    except ValueError:
        return None
    if not isinstance(fields, dict) or fields.get("u") != user_id or fields.get("r") != route:
        return None
    expires, model = fields.get("e"), fields.get("m")
    if type(expires) is not int or not isinstance(model, str):
        return None
    current = time.time() if now is None else now
    if not current <= expires <= current + ASSERTION_TTL_S + _CLOCK_SKEW_S:
        return None
    return model


def capped_role(role: str | None, ceiling: str | None) -> str:
    """Return the role a request made on behalf of an account with *role* runs with.

    The lower of *role* and *ceiling*, the role of the account whose key made
    the request, and never admin. A role the gateway does not know counts as
    free, as it does in :func:`serving.config.settings.has_role`.
    """
    rank = min(
        ROLE_RANK.get(role or "free", 0),
        ROLE_RANK.get(ceiling or "free", 0),
        ROLE_RANK["admin"] - 1,
    )
    return next(name for name, value in ROLE_RANK.items() if value == rank)


def acting_key(ctx: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return *ctx*'s :data:`ON_BEHALF_KEY_ID` as a dict to spread into a slimmer copy of it.

    Empty for a request made by its own account. The rejection log reads the
    copy's probe trust (:func:`serving.utils.synthetic_probe.is_trusted_probe_caller`).
    """
    key_id = (ctx or {}).get(ON_BEHALF_KEY_ID)
    return {} if key_id is None else {ON_BEHALF_KEY_ID: key_id}
