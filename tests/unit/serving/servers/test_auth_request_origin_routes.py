"""Every route under ``/auth`` that changes anything refuses a page of another origin.

The guard is a dependency of each router under ``/auth``
(:func:`serving.auth.request_origin.require_console_origin`). This walks the
application, as the organization status test does, so a route or a router
added under ``/auth`` without it fails here rather than in a browser.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi.dependencies.utils import get_flat_dependant
from fastapi.routing import APIRoute, _IncludedRouter
from fastapi.testclient import TestClient

from serving.auth.request_origin import SAFE_METHODS, require_console_origin

if TYPE_CHECKING:
    from collections.abc import Iterable


def _routes(entries: Iterable[Any]) -> Iterable[Any]:
    for entry in entries:
        if isinstance(entry, _IncludedRouter):
            yield from entry.effective_route_contexts()
        elif isinstance(entry, APIRoute):
            yield entry


def _unsafe_auth_routes(app: Any) -> list[tuple[str, Any]]:
    """Each unsafe method of each route under ``/auth``, with its route."""
    return [
        (method, route)
        for route in _routes(app.routes)
        if route.path == "/auth" or route.path.startswith("/auth/")
        for method in sorted(set(route.methods or ()) - SAFE_METHODS)
    ]


def test_every_unsafe_route_under_auth_is_guarded() -> None:
    from serving.servers.app import create_app

    routes = _unsafe_auth_routes(create_app())
    unguarded = [
        f"{method} {route.path}"
        for method, route in routes
        if require_console_origin
        not in {dependency.call for dependency in get_flat_dependant(route.dependant).dependencies}
    ]

    # The walk reaches sign-in, phone, single sign-on, two-factor and setup routes.
    paths = {route.path for _, route in routes}
    for path in ("/auth/login", "/auth/phone/login", "/auth/sso/discover"):
        assert path in paths
    assert {"/auth/two-factor/setup", "/auth/setup/admin"} <= paths
    assert unguarded == []


def test_the_application_refuses_in_its_own_error_shape() -> None:
    """Through the real middleware and error handlers, before any route runs."""
    from serving.servers.app import create_app

    client = TestClient(create_app())
    response = client.post(
        "/auth/logout-all",
        headers={
            "Origin": "https://staging.example.org",
            "Sec-Fetch-Site": "same-site",
            "Cookie": "refresh_token=anything",
        },
    )

    assert response.status_code == 403
    assert response.json()["error"]["type"] == "cross_origin_request"
    assert "set-cookie" not in response.headers
