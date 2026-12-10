"""The request context a shadow runs in, the caller it runs as, and the sample's mark.

A shadow never runs in the user's request context. It runs in a task of its
own, in an empty :class:`contextvars.Context` that :func:`shadow_context` seeds
with what the gateway's pipeline reads before it writes the caller in itself,
and nothing that would charge, hold or bind anything of the user's:

- its own request id (``shd_…``), so its log lines, admission terms and
  routing observations are its own. The pipeline is handed the same id
  (``ExecutionContext.shadow``) instead of minting one;
- the caller's role, ``free`` when unknown: a request with no role reads as an
  internal, unrestricted one, which may spend upstream keys reserved for a
  higher tier;
- the user's pricing instant and snapshot, so both arms are priced alike, and
  the user's arrival time, so an admission process sees the same elapsed time;
- an upstream priority: the lowest, or the one the user's request got;
- no waiting for an upstream slot (``UPSTREAM_NO_WAIT``): a shadow takes one
  that is free at once or none (``UpstreamQueueWaitExpired``, recorded as
  ``no_capacity``). Not a queue deadline, which a Fixed router replaces with
  its own around each attempt: no router sets this, so it holds in router mode
  too;
- ``SHADOW_RUN``, the experiment's id, which the isolation guards and the
  alert handler read (:mod:`serving.experiments.isolation`).

It never carries a spend reservation, a project, an engine hold, or a dispatch
watch or record, so a shadow cannot charge the user, count against their
project, hold their engine slot or report on their dispatch.

The caller a shadow runs as (:func:`shadow_caller`) is the user, with three
changes. It has no spend check, so nothing reports usage for it. Its key hash
is moved into the experiment's own namespace (``shd:<experiment>:<digest>``),
which moves the affinity key derived from it too: one conversation's shadows
keep to one key and endpoint of the target, as the user's requests do on
theirs, and never share a key-pool binding, a prefix-cache session or an
admission session with them. And it is named after the experiment, so
anything naming the callers of a failure (circuit alerts) names the
experiment, never the user. The user id stays: auto mode's sessions and the
Responses history are keyed by it, and the access checks must read the caller
as they read the user's own request.

The user's request carries its sample as an :class:`ExperimentFork`
(``req_ctx.EXPERIMENT_FORK``), which the request logger copies into the
metadata of the request's ``api_logs`` row. That mark is how the user's arm
finds its shadow (:mod:`serving.experiments.pairs`).
"""

from __future__ import annotations

import contextvars
import hashlib
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from routing import prefill_load
from serving.experiments.filters import DEFAULT_ROLE
from serving.spend_ledger import SPEND_CHECK_KEY
from serving.utils import context as req_ctx
from serving.utils.request_ip import derive_affinity_key

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from serving.utils.request_ip import ClientIpInfo

#: What every shadow's request id starts with.
SHADOW_REQUEST_PREFIX = "shd_"
#: What a value moved into an experiment's namespace starts with.
_NAMESPACE_PREFIX = "shd:"

_NAMESPACE_PERSON = b"exp-namespace"


@dataclass(frozen=True, slots=True)
class ExperimentFork:
    """The sample a user's request is part of, as its request context carries it."""

    experiment_id: str
    #: The experiment's version when the sample was taken.
    experiment_version: int
    #: The shadow's request id: the key its pair is open under.
    shadow_request_id: str

    def log_tag(self) -> dict[str, Any]:
        """The mark the request's ``api_logs`` row carries in its metadata (``experiment``)."""
        return {
            "id": self.experiment_id,
            "version": self.experiment_version,
            "shadow_request_id": self.shadow_request_id,
        }


def new_shadow_request_id() -> str:
    """A fresh id for one shadow: ``shd_`` and 24 hex digits."""
    return f"{SHADOW_REQUEST_PREFIX}{secrets.token_hex(12)}"


def is_shadow_request_id(request_id: object) -> bool:
    """Whether *request_id* names a shadow rather than a user's request."""
    return isinstance(request_id, str) and request_id.startswith(SHADOW_REQUEST_PREFIX)


def namespaced(experiment_id: str, value: str | None) -> str | None:
    """*value* in the experiment's own namespace, or None when there is none.

    Equal values map alike, so a conversation stays one conversation on the
    target; the digest keeps the user's own key out of the shadow's context.
    """
    if not value:
        return None
    digest = hashlib.blake2b(
        f"{experiment_id}\x00{value}".encode("utf-8", "surrogatepass"),
        digest_size=12,
        person=_NAMESPACE_PERSON,
    ).hexdigest()
    return f"{_NAMESPACE_PREFIX}{experiment_id}:{digest}"


def shadow_priority(priority: str, prefill_tokens: int) -> int:
    """The upstream priority a shadow is sent with.

    Only a route with priority scheduling forwards it. ``lowest`` is the
    scheduling tier of an elephant prefill, so a shadow on a shared engine runs
    after everything else; ``faithful`` is the tier the user's request got.
    Both are read when called, as the tiers can be overridden at runtime.

    Args:
        priority: The experiment's ``priority``: ``lowest`` or ``faithful``.
        prefill_tokens: The prompt's estimated tokens
            (``routing.prefill_load.estimate_prefill_tokens``).

    Returns:
        The priority integer; higher runs first.
    """
    if priority == "faithful":
        return prefill_load.priority_for_prefill(prefill_tokens)
    return prefill_load.PRIORITY_ELEPHANT


def shadow_caller(
    user_ctx: Mapping[str, Any],
    *,
    experiment_id: str,
    client_ip: ClientIpInfo,
) -> dict[str, Any]:
    """The caller a shadow of *experiment_id* runs as, as the module docstring describes.

    Args:
        user_ctx: The authenticated caller of the user's request.
        experiment_id: The experiment the shadow belongs to.
        client_ip: The user's resolved client address, which their affinity
            key falls back to when they presented no key.

    Returns:
        A new caller mapping; *user_ctx* is left as it was.
    """
    caller = {k: v for k, v in user_ctx.items() if k != SPEND_CHECK_KEY}
    affinity = derive_affinity_key(
        user_ctx.get("auth_key_hash"),
        client_ip,
        grant_id=user_ctx.get("agent_grant_id"),
    )
    # None keeps the shadow non-sticky, as the user's request was.
    caller["auth_key_hash"] = namespaced(experiment_id, affinity)
    caller["user_name"] = f"experiment {experiment_id}"
    return caller


def shadow_context(
    *,
    experiment_id: str,
    shadow_request_id: str,
    role: str | None,
    priority: int,
    primary_context: Mapping[str, Any],
) -> contextvars.Context:
    """An empty context, seeded for one shadow as the module docstring describes.

    Args:
        experiment_id: The experiment the shadow belongs to.
        shadow_request_id: The shadow's own request id.
        role: The caller's role, if known.
        priority: The upstream priority to send (:func:`shadow_priority`).
        primary_context: The user's request context, read for the pricing
            instant, the pricing snapshot and the arrival time only.

    Returns:
        A context to run the shadow's task in.
    """
    seed: dict[str, Any] = {
        "request_id": shadow_request_id,
        req_ctx.USER_ROLE: role or DEFAULT_ROLE,
        req_ctx.UPSTREAM_PRIORITY: priority,
        req_ctx.UPSTREAM_NO_WAIT: True,
        req_ctx.SHADOW_RUN: experiment_id,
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
