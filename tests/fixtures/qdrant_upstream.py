"""A stand-in for the shared Qdrant behind the gateway's ``/v1/qdrant`` proxy.

:class:`FakeQdrant` answers ``AsyncHTTPClient.request``, the one call the proxy
makes upstream, so a test puts it in place of ``AsyncHTTPClient.shared()``. It
keeps the collections created through it as Qdrant does -- their settings,
strict mode included, and their payload indexes -- so the requests the proxy
makes of its own around a create or a write see what a real instance would
answer. ``GET /collections`` answers :attr:`FakeQdrant.listing` with those
collections added; every other request answers what
:meth:`FakeQdrant.set_response` set.

``applies_strict_mode = False`` stands for a Qdrant that ignores strict mode,
``create_delay`` for the time Qdrant takes to create a collection, and
``while_creating`` for what another gateway process does meanwhile.
:data:`IDE_COLLECTION` is the collection the proxy exists for.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Callable

#: The collection Roo Code and Kilo Code create for a workspace, sized for bge-m3.
IDE_COLLECTION: dict[str, Any] = {
    "vectors": {"size": 1024, "distance": "Cosine", "on_disk": True},
    "hnsw_config": {"m": 64, "ef_construct": 512, "on_disk": True},
}

_COLLECTION_PATH = re.compile(r"collections/([^/]+)(/.*)?")


def _answer(result: Any, status: int = 200) -> tuple[int, bytes, str]:
    body = {"result": result, "status": "ok", "time": 0.0}
    return status, json.dumps(body).encode(), "application/json"


def _error(status: int, message: str) -> tuple[int, bytes, str]:
    return status, json.dumps({"status": {"error": message}}).encode(), "application/json"


class FakeQdrant:
    """A controllable Qdrant upstream, with the collections created through it."""

    def __init__(self) -> None:
        self.last_request: dict[str, Any] | None = None
        self.requests: list[dict[str, Any]] = []
        self._status = 200
        self._body = b"{}"
        self._content_type = "application/json"
        #: What ``GET /collections`` answers before the collections in
        #: :attr:`collections` are added: the instance's other collections.
        self.listing = b'{"result":{"collections":[]}}'
        #: Collections created through the fake or added with
        #: :meth:`add_collection`: name -> ``{"config": ..., "payload_schema": ...}``.
        self.collections: dict[str, dict[str, Any]] = {}
        self.applies_strict_mode = True
        self.create_delay = 0.0
        self.while_creating: Callable[[str], None] | None = None

    def set_response(
        self, status: int = 200, body: bytes = b"{}", content_type: str = "application/json"
    ) -> None:
        """Answer every request the fake does not model with this response."""
        self._status = status
        self._body = body
        self._content_type = content_type

    def add_collection(
        self,
        name: str,
        *,
        strict_mode: dict[str, Any] | None = None,
        payload_schema: dict[str, Any] | None = None,
    ) -> None:
        """Hold a collection made without the proxy, such as one from before it set strict mode."""
        config = {} if strict_mode is None else {"strict_mode_config": dict(strict_mode)}
        self.collections[name] = {"config": config, "payload_schema": dict(payload_schema or {})}

    def names(self) -> list[str]:
        """Every collection the instance holds, as ``GET /collections`` lists them."""
        try:
            listed = [entry["name"] for entry in json.loads(self.listing)["result"]["collections"]]
        except (ValueError, KeyError, TypeError):
            listed = []
        return listed + [name for name in self.collections if name not in listed]

    def requests_to(self, method: str, suffix: str) -> list[dict[str, Any]]:
        """The requests made with *method* to a URL whose path ends with *suffix*."""
        return [
            r
            for r in self.requests
            if r["method"] == method and urlsplit(r["url"]).path.endswith(suffix)
        ]

    async def request(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
        max_body_bytes: int | None = None,
    ) -> tuple[int, bytes, str]:
        """Answer one request as ``AsyncHTTPClient.request`` does: status, body, content type."""
        self.last_request = {
            "method": method,
            "url": url,
            "data": data,
            "headers": headers,
            "max_body_bytes": max_body_bytes,
        }
        self.requests.append(self.last_request)
        path = urlsplit(url).path.lstrip("/")
        if method == "GET" and path == "collections":
            if not self.collections:
                return 200, self.listing, "application/json"
            return _answer({"collections": [{"name": name} for name in self.names()]})
        match = _COLLECTION_PATH.fullmatch(path)
        if match:
            answer = await self._collection(method, match.group(1), match.group(2) or "", data)
            if answer is not None:
                return answer
        return self._status, self._body, self._content_type

    async def _collection(
        self, method: str, name: str, rest: str, data: bytes | None
    ) -> tuple[int, bytes, str] | None:
        if rest == "" and method == "PUT":
            return await self._create(name, data)
        held = self.collections.get(name)
        if held is None:
            return None
        if rest == "" and method == "GET":
            config = {
                "params": {
                    key: held["config"][key]
                    for key in ("vectors", "on_disk_payload")
                    if key in held["config"]
                },
                "hnsw_config": held["config"].get("hnsw_config", {}),
            }
            if "strict_mode_config" in held["config"]:
                config["strict_mode_config"] = held["config"]["strict_mode_config"]
            return _answer(
                {"status": "green", "config": config, "payload_schema": held["payload_schema"]}
            )
        if rest == "" and method == "PATCH":
            update = json.loads(data) if data else {}
            strict_mode = update.get("strict_mode_config")
            if isinstance(strict_mode, dict) and self.applies_strict_mode:
                held["config"]["strict_mode_config"] = {
                    **held["config"].get("strict_mode_config", {}),
                    **strict_mode,
                }
            return _answer(True)
        if rest == "" and method == "DELETE":
            del self.collections[name]
            return _answer(True)
        if rest == "/index" and method == "PUT":
            index = json.loads(data) if data else {}
            held["payload_schema"][index["field_name"]] = {"params": index.get("field_schema")}
            return _answer({"operation_id": 1, "status": "completed"})
        return None

    async def _create(self, name: str, data: bytes | None) -> tuple[int, bytes, str]:
        if self.create_delay:
            await asyncio.sleep(self.create_delay)
        if self.while_creating is not None:
            self.while_creating(name)
        if name in self.names():
            return _error(409, f"Wrong input: Collection `{name}` already exists!")
        config = json.loads(data) if data else {}
        if not self.applies_strict_mode:
            config.pop("strict_mode_config", None)
        self.collections[name] = {"config": config, "payload_schema": {}}
        return _answer(True)
