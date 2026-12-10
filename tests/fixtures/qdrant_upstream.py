"""A stand-in for the shared Qdrant behind the gateway's ``/v1/qdrant`` proxy.

:class:`FakeQdrant` answers ``AsyncHTTPClient.request``, the one call the proxy
makes upstream, so a test puts it in place of ``AsyncHTTPClient.shared()``;
:func:`serve_over_tcp` serves it on 127.0.0.1 instead, for the gateway's own
HTTP client. It reads the path of a request as Qdrant does
(:func:`qdrant_path`), so a test sees the collection Qdrant would act on rather
than the name the proxy put in its URL, and refuses a collection name Qdrant
refuses.

It keeps the collections created through it as Qdrant does -- their settings,
strict mode included, and their payload indexes -- so the requests the proxy
makes of its own around a create or a write see what a real instance would
answer. ``GET /collections`` answers :attr:`FakeQdrant.listing` with those
collections added; every other request answers what
:meth:`FakeQdrant.set_response` set.

As Qdrant does, it applies the creates and deletes it takes one at a time, in
the order it took them, and whatever becomes of their requests: a caller that
stops waiting for one does not stop it. :meth:`FakeQdrant.busy` holds them all
back, as a slow create would, and :meth:`FakeQdrant.settled` waits until they
are applied.

``applies_strict_mode = False`` stands for a Qdrant that ignores strict mode,
``create_delay`` for the time Qdrant takes to create a collection, and
``while_creating`` for what another gateway process does meanwhile.
``create_status = 500`` stands for a distributed Qdrant that answers a create
it stopped waiting for with an error and applies it all the same (unless
``applies_creates`` is False): the error is answered at once, before the
create is applied when something holds it back. ``create_answer_delay`` stands
for an answer that comes after the collection is made: past the caller's
timeout, none at all. ``delete_status`` does the same for a delete: a 5xx is
answered at once and the delete applied all the same, a 4xx refuses it.
:data:`IDE_COLLECTION` is the collection the proxy exists for.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from aiohttp import web
from yarl import URL

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine

#: The collection Roo Code and Kilo Code create for a workspace, sized for bge-m3.
IDE_COLLECTION: dict[str, Any] = {
    "vectors": {"size": 1024, "distance": "Cosine", "on_disk": True},
    "hnsw_config": {"m": 64, "ef_construct": 512, "on_disk": True},
}

#: The characters Qdrant refuses in a collection name (``validate_collection_name``).
#: A ``%`` is not one of them.
_REFUSED_NAME_CHARS = frozenset('<>:"/\\|?*\x00\x1f')


def qdrant_path(url: str) -> list[str]:
    """The path segments Qdrant reads from a request the gateway makes to *url*.

    The gateway's HTTP client (aiohttp) requotes the URL it is given: yarl
    decodes an escape of a character that needs none (``%41`` to ``A``) and
    keeps the others (``%25``). Qdrant's HTTP layer (actix-web) then decodes
    each segment of the path it receives once (``%25`` to ``%``).
    """
    raw = URL(url).raw_path.strip("/")
    return [unquote(segment) for segment in raw.split("/")] if raw else []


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
        #: The status a valid create is answered with in place of 200 (or of
        #: 409, for a name Qdrant holds): that of a create whose commit Qdrant
        #: stopped waiting for, which it applies all the same unless
        #: ``applies_creates`` is False. It is answered at once, without
        #: waiting for the create to be applied.
        self.create_status = 200
        self.applies_creates = True
        #: Seconds between making a collection and answering its create with
        #: 200 or 409.
        self.create_answer_delay = 0.0
        #: The status a delete of a collection is answered with in place of
        #: 200. A 5xx is that of a delete whose commit Qdrant stopped waiting
        #: for: answered at once, and applied all the same. A 4xx is a refusal:
        #: nothing is deleted.
        self.delete_status = 200
        #: Held while a create or a delete is applied, as Qdrant holds its
        #: ``collection_create_lock``: one at a time, in the order taken.
        self._collection_lock = asyncio.Lock()
        #: The creates and deletes taken and not yet applied.
        self._applying: set[asyncio.Task[Any]] = set()

    async def settled(self) -> None:
        """Wait until every create and delete the instance has taken is applied."""
        while self._applying:
            await asyncio.wait(set(self._applying))

    @asynccontextmanager
    async def busy(self) -> AsyncIterator[None]:
        """Hold back every create and delete until the block ends, as a slow create would.

        Those taken meanwhile are applied afterwards, in the order taken.
        """
        async with self._collection_lock:
            yield

    def _take(self, apply: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Apply a create or a delete in turn, whatever becomes of the request that asked for it."""

        async def in_turn() -> Any:
            async with self._collection_lock:
                return await apply

        task = asyncio.ensure_future(in_turn())
        self._applying.add(task)
        task.add_done_callback(self._applying.discard)
        return task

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
        """The requests made with *method* to a path, as Qdrant reads it, ending with *suffix*."""
        return [r for r in self.requests if r["method"] == method and r["path"].endswith(suffix)]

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
        """Answer one request as ``AsyncHTTPClient.request`` does: status, body, content type.

        As there, no answer within *timeout*'s total raises :class:`TimeoutError`.
        """
        segments = qdrant_path(url)
        self.last_request = {
            "method": method,
            "url": url,
            "path": "/" + "/".join(segments),
            "data": data,
            "headers": headers,
            "max_body_bytes": max_body_bytes,
        }
        self.requests.append(self.last_request)
        async with asyncio.timeout(getattr(timeout, "total", None)):
            return await self._respond(method, segments, data)

    async def _respond(
        self, method: str, segments: list[str], data: bytes | None
    ) -> tuple[int, bytes, str]:
        if method == "GET" and segments == ["collections"]:
            if not self.collections:
                return 200, self.listing, "application/json"
            return _answer({"collections": [{"name": name} for name in self.names()]})
        if len(segments) >= 2 and segments[0] == "collections":
            rest = "".join(f"/{segment}" for segment in segments[2:])
            answer = await self._collection(method, segments[1], rest, data)
            if answer is not None:
                return answer
        return self._status, self._body, self._content_type

    async def _collection(
        self, method: str, name: str, rest: str, data: bytes | None
    ) -> tuple[int, bytes, str] | None:
        if rest == "" and method == "PUT":
            return await self._create(name, data)
        if rest == "" and method == "DELETE":
            return await self._remove(name)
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
        if rest == "/index" and method == "PUT":
            index = json.loads(data) if data else {}
            held["payload_schema"][index["field_name"]] = {"params": index.get("field_schema")}
            return _answer({"operation_id": 1, "status": "completed"})
        return None

    async def _create(self, name: str, data: bytes | None) -> tuple[int, bytes, str]:
        if not 1 <= len(name) <= 255 or any(char in _REFUSED_NAME_CHARS for char in name):
            return _error(422, f"Validation error in path parameters: collection name {name!r}")
        applying = self._take(self._apply_create(name, data))
        if self.create_status != 200:
            # Answered without waiting for the create, once it is queued:
            # Qdrant has a create in its log before it stops waiting for it.
            await asyncio.sleep(0)
            return _error(
                self.create_status,
                "Service internal error: waiting for consensus operation commit failed",
            )
        exists = await asyncio.shield(applying)
        if self.create_answer_delay:
            await asyncio.sleep(self.create_answer_delay)
        if exists:
            return _error(409, f"Wrong input: Collection `{name}` already exists!")
        return _answer(True)

    async def _apply_create(self, name: str, data: bytes | None) -> bool:
        """Make the collection unless the instance holds it already; whether it did hold it."""
        if self.create_delay:
            await asyncio.sleep(self.create_delay)
        if self.while_creating is not None:
            self.while_creating(name)
        exists = name in self.names()
        if not exists and self.applies_creates:
            config = json.loads(data) if data else {}
            if not self.applies_strict_mode:
                config.pop("strict_mode_config", None)
            self.collections[name] = {"config": config, "payload_schema": {}}
        return exists

    async def _remove(self, name: str) -> tuple[int, bytes, str] | None:
        """Answer a delete of a collection: ``None`` for one the fake does not hold."""
        if 400 <= self.delete_status < 500:
            return _error(self.delete_status, f"Forbidden: collection `{name}` is not deleted")
        applying = self._take(self._delete(name))
        if self.delete_status != 200:
            # As for a create: queued, then answered without waiting for it.
            await asyncio.sleep(0)
            return _error(
                self.delete_status,
                "Service internal error: waiting for consensus operation commit failed",
            )
        # Shielded: a caller that gives up ends its wait, not the delete.
        if await asyncio.shield(applying):
            return _answer(True)
        return None

    async def _delete(self, name: str) -> bool:
        """Remove a collection created through the fake; whether it held one."""
        return self.collections.pop(name, None) is not None


@asynccontextmanager
async def serve_over_tcp(fake: FakeQdrant) -> AsyncIterator[str]:
    """Serve *fake* on 127.0.0.1 for the gateway's own HTTP client; yields its base URL.

    Each request reaches :meth:`FakeQdrant.request` with the path that came
    over the wire, so what the client does to a URL is part of what is tested.
    """

    async def handle(request: web.Request) -> web.Response:
        status, body, content_type = await fake.request(
            request.method,
            f"http://qdrant{request.raw_path}",
            data=await request.read() or None,
            headers=dict(request.headers),
        )
        return web.Response(status=status, body=body, headers={"Content-Type": content_type})

    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()
