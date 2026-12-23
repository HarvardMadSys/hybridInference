"""Sanity test for the admin router package split.

Verifies that no route is served twice once __init__.py aggregates all sub-routers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi.routing import APIRoute

from serving.servers.routers import admin

if TYPE_CHECKING:
    from fastapi import APIRouter


def _admin_api_routes() -> list[APIRoute]:
    """Flatten ``admin.router`` to its leaf ``APIRoute`` objects.

    FastAPI >= 0.137 includes sub-routers lazily: ``admin.router.routes`` holds
    ``_IncludedRouter`` wrappers (with no flat ``path``) rather than the
    flattened routes earlier versions produced. Recurse through each wrapper's
    ``original_router`` to recover the real routes. A loud failure here on a
    future FastAPI change is intentional — it signals this introspection needs
    revisiting rather than silently counting zero routes.
    """

    def walk(router: APIRouter):
        for route in router.routes:
            included = getattr(route, "original_router", None)
            if included is not None:
                yield from walk(included)
            elif isinstance(route, APIRoute):
                yield route

    return list(walk(admin.router))


def test_admin_routes_have_no_path_collisions() -> None:
    """Each (method, path) tuple appears at most once."""
    seen: set[tuple[str, str]] = set()
    for r in _admin_api_routes():
        for method in r.methods:
            key = (method, r.path)
            assert key not in seen, f"duplicate route: {method} {r.path}"
            seen.add(key)
    assert seen
