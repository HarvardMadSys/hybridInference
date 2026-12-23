"""Runtime resolver for per-route admin state: disabled and removed routes.

A route present in the snapshot is excluded from routing: the router zeroes its
weight, so weighted selection, every retry and fallback loop, the offload pick
and RouteWise's candidate set all skip it (each already gates on ``weight > 0``).
The route's configuration and weights are left as they are, so enabling it
again restores exactly what it had. A *removed* config route is also taken out
of the route table at boot, or by the refresh loop once states that could not
be read at boot load; until then (another process, a failed table update) the
exclusion alone keeps it from being selected.

Routes are named by their route id (``routing.endpoints.route_id_for_adapter``),
which survives an edit that moves the endpoint. The snapshot is read
synchronously during routing, like :class:`DisabledProviderResolver`.
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Any


@dataclass(frozen=True)
class RouteState:
    """One route's admin state; a route with neither flag has no state."""

    disabled: bool = False
    removed: bool = False

    @property
    def excluded(self) -> bool:
        """Whether routing must not select the route."""
        return self.disabled or self.removed


ENABLED = RouteState()


class RouteStateResolver:
    """Hold per-route admin state for synchronous routing reads.

    A local write advances the generation, so a reload that read its rows before
    the write cannot undo it.
    """

    def __init__(self, store: Any) -> None:
        self._store = store
        self._states: dict[tuple[str, str], RouteState] = {}
        self._generation = 0
        self._lock = RLock()
        # "never" until a load is attempted, "failed" while none has succeeded.
        self._load_state = "never"

    @property
    def ready(self) -> bool:
        """Whether admin writes can build on the snapshot.

        False from a failed first load until a load succeeds: an unread
        snapshot is unknown, not empty, and a write based on it would overwrite
        the stored flags. A later failed reload keeps the last good snapshot,
        and a resolver never asked to load holds what it is given.
        """
        with self._lock:
            return self._load_state != "failed"

    async def load_all(self) -> bool:
        """Reload every route state and return whether the snapshot changed.

        A local write during the read makes the rows stale, so they are read
        again: returning would hide a change another process made.

        Raises:
            RuntimeError: If local writes overlapped every read.
        """
        for _attempt in range(3):
            with self._lock:
                generation = self._generation
            try:
                rows = await self._store.list_all_provider_route_states()
            except Exception:
                with self._lock:
                    if self._load_state == "never":
                        self._load_state = "failed"
                raise
            states = {
                (str(row["model_id"]), str(row["route_id"])): RouteState(
                    disabled=bool(row["disabled"]),
                    removed=bool(row["removed"]),
                )
                for row in rows
                if row["disabled"] or row["removed"]
            }
            with self._lock:
                if generation != self._generation:
                    continue
                changed = states != self._states
                self._states = states
                self._load_state = "loaded"
                return changed
        raise RuntimeError("local writes kept overlapping the read of the route states")

    def get(self, model_id: str, route_id: str) -> RouteState:
        """Return a route's state (enabled when it has none)."""
        with self._lock:
            return self._states.get((model_id, route_id), ENABLED)

    def is_excluded(self, model_id: str, route_id: str) -> bool:
        """Return whether routing must skip the route (sync snapshot)."""
        return self.get(model_id, route_id).excluded

    def removed_routes(self) -> list[tuple[str, str]]:
        """Return the (model id, route id) of every removed route."""
        with self._lock:
            return sorted(key for key, state in self._states.items() if state.removed)

    def set_state(self, model_id: str, route_id: str, state: RouteState) -> None:
        """Update the snapshot after a successful admin write."""
        with self._lock:
            self._generation += 1
            if state.excluded:
                self._states[(model_id, route_id)] = state
            else:
                self._states.pop((model_id, route_id), None)

    def clear_model(self, model_id: str) -> None:
        """Forget every state of a removed model."""
        with self._lock:
            self._generation += 1
            self._states = {key: value for key, value in self._states.items() if key[0] != model_id}
