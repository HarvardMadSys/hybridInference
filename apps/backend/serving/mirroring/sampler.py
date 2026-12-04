"""Which requests a mirror test samples, and which route a copy takes.

A request is sampled when a keyed BLAKE2b of its unit, read as a fraction of
2**64, is below the test's rate. The key is the test's salt, so lowering the
rate keeps a subset of the requests already sampled, and tests that share a
salt sample the same requests. The same hash, under another personalization,
picks a target route by weight, so one conversation keeps its route.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from collections.abc import Sequence

T = TypeVar("T")

_SAMPLE_PERSON = b"tm-sample"
_PICK_PERSON = b"tm-pick"
_SCALE = float(2**64)


def unit_key(
    sample_by: str,
    *,
    request_id: str,
    caller: str | None,
    affinity_key: str | None,
    session_id: str | None,
) -> str:
    """The unit a test samples by, as one string.

    ``conversation`` is the caller's affinity key and session id together, so a
    whole conversation is copied or none of it, and the target's prefix cache
    sees what production's does; with neither, the caller. ``caller`` is the
    account. ``request`` is the request alone. A unit with nothing to go on
    falls back to the request.

    Args:
        sample_by: ``conversation``, ``caller`` or ``request``.
        request_id: The user's request id.
        caller: The account the request is charged to, if known.
        affinity_key: The request's affinity key, if any.
        session_id: The request's session id, if any.

    Returns:
        A string naming the unit; equal units sample alike.
    """
    if sample_by == "conversation" and (affinity_key or session_id):
        return f"conversation:{caller or ''}:{affinity_key or ''}:{session_id or ''}"
    if sample_by in ("conversation", "caller") and caller:
        return f"caller:{caller}"
    return f"request:{request_id}"


def fraction(salt: str, unit: str, *, person: bytes = _SAMPLE_PERSON) -> float:
    """A keyed hash of *unit* under *salt*, as a fraction in [0, 1)."""
    digest = hashlib.blake2b(
        unit.encode("utf-8", "surrogatepass"),
        key=salt.encode("utf-8"),
        digest_size=8,
        person=person,
    ).digest()
    return int.from_bytes(digest, "big") / _SCALE


def is_sampled(rate: float, salt: str, unit: str) -> bool:
    """Whether a test with *rate* and *salt* samples *unit*."""
    return fraction(salt, unit) < rate


def weighted_pick(salt: str, unit: str, choices: Sequence[tuple[T, float]]) -> T | None:
    """Pick one of *choices* by weight, the same one every time for *unit*.

    Choices with a weight of 0 or less are never picked.

    Args:
        salt: The test's salt.
        unit: The sampling unit, so one conversation keeps its route.
        choices: ``(item, weight)`` pairs.

    Returns:
        The item picked, or None when no choice has a positive weight.
    """
    live = [(item, weight) for item, weight in choices if weight > 0]
    if not live:
        return None
    point = fraction(salt, unit, person=_PICK_PERSON) * sum(weight for _, weight in live)
    reached = 0.0
    for item, weight in live:
        reached += weight
        if point < reached:
            return item
    # Rounding can leave the point at the very end of the last weight.
    return live[-1][0]
