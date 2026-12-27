"""Stream chunk inspection for the hybrid streaming path.

The hybrid layer forwards backend chunks one at a time and must not reinterpret
them: a fallback is allowed only until the client can see something, and after
that the stream belongs to one backend. Two questions decide that:

``is_client_visible``
    Does this chunk carry anything the client will actually see? Backends emit a
    synthetic routing chunk first (``{"choices": [], "_routing": {...}}``) which
    the serving layer drops, so it does not commit an attempt.
``tag_backend_chunk``
    Which backend served this chunk? Recorded inside an existing ``_routing``
    object; every other chunk is returned untouched.

Both helpers are pure: they read a structured chunk dict and, at most, add one
key to its routing payload without serializing or deserializing JSON. Neither
decides whether to fall back -- that stays with :mod:`routing.hybrid` -- and
neither changes framing or ordering.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from serving.stream import STREAM_KEEPALIVE_TICK

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["carries_routing", "is_client_visible", "tag_backend_chunk"]


def carries_routing(chunk: Any) -> bool:
    """Return whether ``chunk`` is a structured chunk carrying ``_routing``."""
    return isinstance(chunk, dict) and "_routing" in chunk


def is_client_visible(chunk: Any) -> bool:
    """Return whether ``chunk`` carries anything the client will actually see.

    Mirrors the serving layer's own contract (``openai_chat_serializer.
    sanitize_chunk``): a chunk is dropped before it reaches the client exactly
    when it carries ``_routing`` metadata, no ``choices`` and no ``usage``. That
    is the shape of the synthetic routing chunk every backend emits first, and of
    the attempt-history chunk the hybrid layer injects.

    Nothing else is treated as invisible, so anything unrecognised -- a
    keep-alive, ``[DONE]``, a byte payload -- counts as committed. Being wrong
    in that direction only forgoes a fallback; being wrong the other way would
    splice two answers into one stream.
    """
    if chunk is STREAM_KEEPALIVE_TICK:
        return False
    if not isinstance(chunk, dict) or "_routing" not in chunk:
        return True
    return bool(chunk.get("choices")) or chunk.get("usage") is not None


def tag_backend_chunk(
    chunk: Any,
    backend_name: str,
    *,
    stamp: Callable[[dict[str, Any]], None] | None = None,
) -> Any:
    """Record the serving backend in a structured chunk's routing payload.

    Only chunk dicts that already carry a ``_routing`` dict are copied and
    tagged; everything else -- keep-alives, content deltas, the terminal
    ``[DONE]`` -- is forwarded untouched. ``stamp`` edits the same routing
    object so a caller adds what it must say in one pass.
    """
    if not isinstance(chunk, dict):
        return chunk
    routing = chunk.get("_routing")
    if not isinstance(routing, dict):
        return chunk
    updated_routing = dict(routing)
    updated_routing.setdefault("backend", backend_name)
    if stamp is not None:
        stamp(updated_routing)
    return {**chunk, "_routing": updated_routing}
