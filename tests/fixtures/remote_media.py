"""A local server for remote media, a PNG to serve, and the user message and image part
that point at it.

They lived in ``tests/unit/serving/adapters/test_remote_media.py``, which other test
modules imported. Imported from a test module, the helpers loaded a second copy of it;
from here there is one.
"""

from __future__ import annotations

from typing import Any

from aiohttp import web

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _user(*parts: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"role": "user", "content": [{"type": "text", "text": "look"}, *parts]}]


def _image(url: str, **extra: Any) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": url, **extra}}


class _MediaServer:
    def __init__(self) -> None:
        self.hits: list[str] = []
        self.routes: dict[str, Any] = {}

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.hits.append(request.path)
        route = self.routes.get(request.path)
        if route is None:
            return web.Response(status=404)
        return await route(request)


def _serve_bytes(body: bytes, content_type: str, **headers: str):
    async def handler(_request: web.Request) -> web.Response:
        return web.Response(body=body, headers={"Content-Type": content_type, **headers})

    return handler
