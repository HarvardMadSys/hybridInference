"""The request context a copy runs in.

A copy never runs in the user's request context. It runs in a task of its own,
in an empty :class:`contextvars.Context` that :func:`mirror_context` seeds with
what an upstream call reads, and nothing that would charge, hold or bind
anything of the user's:

- its own request id (``mir_…``), so its log lines, admission terms and
  routing observations are its own;
- the caller's role, ``free`` when unknown: a request with no role reads as an
  internal, unrestricted one, which may spend upstream keys reserved for a
  higher tier;
- the user's affinity key and session, moved into the test's own namespace
  (``mirror:<test>:<digest>``): one conversation's copies keep to one key and
  endpoint of the target, as the user's requests do on theirs, and never share
  a key-pool binding, a prefix-cache session or an admission session with them;
- ``traffic_mirror:<test>`` as the user, so anything naming the callers of a
  failure (circuit alerts, remote media budgets) names the test;
- the user's pricing instant and snapshot, so both arms are priced alike, and
  the user's arrival time, so admission sees the same elapsed time;
- an upstream priority: the lowest, or the one the user's request got;
- no waiting for an upstream slot (``UPSTREAM_NO_WAIT``): a copy takes one
  that is free at once or none (``UpstreamQueueWaitExpired``, recorded as
  ``no_capacity``). Not a queue deadline, which a Fixed router replaces with
  its own around each attempt: no router sets this, so it holds in router mode
  too.

It never carries a spend reservation, a project, an engine hold, or a dispatch
watch or record, so a copy cannot charge the user, count against their project,
hold their engine slot or report on their dispatch.
"""

from __future__ import annotations

import contextvars
import hashlib
import secrets
from typing import TYPE_CHECKING, Any

from routing import prefill_load
from serving.mirroring.filters import DEFAULT_ROLE
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

#: What every copy's request id starts with.
MIRROR_REQUEST_PREFIX = "mir_"
#: What the user id of every copy starts with; the test id follows.
MIRROR_USER_PREFIX = "traffic_mirror:"

_NAMESPACE_PERSON = b"tm-namespace"


def new_mirror_request_id() -> str:
    """A fresh id for one copy: ``mir_`` and 24 hex digits."""
    return f"{MIRROR_REQUEST_PREFIX}{secrets.token_hex(12)}"


def is_mirror_request_id(request_id: object) -> bool:
    """Whether *request_id* names a copy rather than a user's request."""
    return isinstance(request_id, str) and request_id.startswith(MIRROR_REQUEST_PREFIX)


def mirror_user_id(test_id: str) -> str:
    """The user id a copy of *test_id* runs as."""
    return f"{MIRROR_USER_PREFIX}{test_id}"


def namespaced(test_id: str, value: str | None) -> str | None:
    """*value* in the test's own namespace, or None when there is none.

    Equal values map alike, so a conversation stays one conversation on the
    target; the digest keeps the user's own key out of the copy's context.
    """
    if not value:
        return None
    digest = hashlib.blake2b(
        f"{test_id}\x00{value}".encode("utf-8", "surrogatepass"),
        digest_size=12,
        person=_NAMESPACE_PERSON,
    ).hexdigest()
    return f"mirror:{test_id}:{digest}"


def copy_priority(priority: str, prefill_tokens: int) -> int:
    """The upstream priority a copy is sent with.

    Only a route with priority scheduling forwards it. ``lowest`` is the
    scheduling tier of an elephant prefill, so a copy on a shared engine runs
    after everything else; ``faithful`` is the tier the user's request got.
    Both are read when called, as the tiers can be overridden at runtime.

    Args:
        priority: The test's ``priority``: ``lowest`` or ``faithful``.
        prefill_tokens: The prompt's estimated tokens
            (``routing.prefill_load.estimate_prefill_tokens``).

    Returns:
        The priority integer; higher runs first.
    """
    if priority == "faithful":
        return prefill_load.priority_for_prefill(prefill_tokens)
    return prefill_load.PRIORITY_ELEPHANT


def mirror_context(
    *,
    test_id: str,
    mirror_request_id: str,
    role: str | None,
    affinity_key: str | None,
    priority: int,
    primary_context: Mapping[str, Any],
) -> contextvars.Context:
    """An empty context, seeded for one copy as the module docstring describes.

    Args:
        test_id: The test the copy belongs to.
        mirror_request_id: The copy's own request id.
        role: The caller's role, if known.
        affinity_key: The user's affinity key; None keeps the copy non-sticky,
            as the user's request was.
        priority: The upstream priority to send (:func:`copy_priority`).
        primary_context: The user's request context, read for the pricing
            instant, the pricing snapshot and the arrival time only.

    Returns:
        A context to run the copy's task in.
    """
    seed: dict[str, Any] = {
        "request_id": mirror_request_id,
        "user_id": mirror_user_id(test_id),
        "user_name": f"traffic mirror {test_id}",
        "affinity_key": namespaced(test_id, affinity_key),
        req_ctx.USER_ROLE: role or DEFAULT_ROLE,
        req_ctx.UPSTREAM_PRIORITY: priority,
        req_ctx.UPSTREAM_NO_WAIT: True,
    }
    pricing_time: datetime | None = primary_context.get(req_ctx.PRICING_TIME)
    if pricing_time is not None:
        seed[req_ctx.PRICING_TIME] = pricing_time
    if req_ctx.PRICING_SNAPSHOT in primary_context:
        seed[req_ctx.PRICING_SNAPSHOT] = primary_context[req_ctx.PRICING_SNAPSHOT]
    received = primary_context.get(req_ctx.REQUEST_RECEIVED)
    if isinstance(received, (int, float)) and not isinstance(received, bool):
        seed[req_ctx.REQUEST_RECEIVED] = received
    context = contextvars.Context()
    context.run(req_ctx.reset_request_scope, **seed)
    return context
