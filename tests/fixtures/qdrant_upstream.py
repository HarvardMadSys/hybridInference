"""A stand-in for the shared Qdrant behind the gateway's ``/v1/qdrant`` proxy.

:class:`FakeQdrant` answers ``AsyncHTTPClient.request``, the one call the proxy
makes upstream, so a test puts it in place of ``AsyncHTTPClient.shared()``;
:func:`serve_over_tcp` serves it on 127.0.0.1 instead, for the gateway's own
HTTP client. It reads the path of a request as Qdrant does
(:func:`qdrant_path`), so a test sees the collection Qdrant would act on rather
than the name the proxy put in its URL, and refuses a collection name Qdrant
refuses. It reads the field of a payload index, in an index create's body and
in a drop's URL, as Qdrant does too (:func:`qdrant_field`): as a JSON path, so
that several spellings name one index, which it reports under one name.

It keeps the collections created through it as Qdrant does -- their settings,
strict mode included, and their payload indexes -- so the requests the proxy
makes of its own around a create or a write see what a real instance would
answer. ``GET /collections`` answers :attr:`FakeQdrant.listing` with those
collections added; every other request answers what
:meth:`FakeQdrant.set_response` set.

As Qdrant does, it applies the creates and deletes of collections and of
payload indexes it takes one at a time, in the order it took them, and
whatever becomes of their requests: a caller that stops waiting for one does
not stop it. :meth:`FakeQdrant.busy` holds them all back, as a slow create
would, and :meth:`FakeQdrant.settled` waits until they are applied.

``applies_strict_mode = False`` stands for a Qdrant that ignores strict mode,
``create_delay`` for the time Qdrant takes to create a collection, and
``while_creating`` for what another gateway process does meanwhile.
``create_status = 500`` stands for a distributed Qdrant that answers a create
it stopped waiting for with an error and applies it all the same (unless
``applies_creates`` is False): the error is answered at once, before the
create is applied when something holds it back; a 4xx refuses the create, and
nothing is applied. ``create_answer_delay`` stands for an answer that comes
after the collection is made: past the caller's timeout, none at all.
``delete_status`` does the same for a delete of a collection or of an index: a
5xx is answered at once and the delete applied all the same, a 4xx refuses it.
``index_status``, ``applies_indexes``, ``index_answer_delay`` and
``while_indexing`` stand for the same as their create counterparts, for an
index create. :data:`IDE_COLLECTION` is the collection the proxy exists for.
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


#: The largest array index Qdrant reads in a JSON path (a ``usize``).
_MAX_PATH_INDEX = 2**64 - 1


def _is_bare_key_char(char: str) -> bool:
    """Whether *char* may be in a key Qdrant writes without quotes: a letter, a digit, _ or -."""
    return char.isalnum() or char in "_-"


def _path_key(path: str, at: int) -> tuple[str, int] | None:
    """The key of a JSON path that starts at *at* in *path*, and where it ends; None for none.

    A key is a run of letters, digits, ``_`` and ``-``, or any text without a
    ``"`` or a ``\\`` between double quotes.
    """
    if path.startswith('"', at):
        end = path.find('"', at + 1)
        if end < 0 or "\\" in path[at + 1 : end]:
            return None
        return path[at + 1 : end], end + 1
    end = at
    while end < len(path) and _is_bare_key_char(path[end]):
        end += 1
    return (path[at:end], end) if end > at else None


def _shown_key(key: str) -> str:
    """*key* as Qdrant writes it in a path: in double quotes only when it must be."""
    return key if key and all(_is_bare_key_char(char) for char in key) else f'"{key}"'


def qdrant_field(name: str) -> str | None:
    """The name Qdrant reports a payload index on field *name* under; None if it cannot read it.

    Qdrant reads a field name as a JSON path (``lib/segment/src/json_path``):
    a key, then any number of ``.`` and a key, ``[n]`` (one element of an
    array) and ``[]`` (every one). It writes the path back with a key quoted
    only when it must be and an index without leading zeros, and reports an
    index under that name: ``"x"`` names ``x``, ``a."b"`` names ``a.b`` and
    ``a[01]`` names ``a[1]``. (Qdrant takes any Unicode letter or digit in a
    key; :meth:`str.isalnum`, which this uses, differs from it on a few.)
    """
    first = _path_key(name, 0)
    if first is None:
        return None
    key, at = first
    shown = [_shown_key(key)]
    while at < len(name):
        if name.startswith(".", at):
            item = _path_key(name, at + 1)
            if item is None:
                return None
            key, at = item
            shown.append(f".{_shown_key(key)}")
        elif name.startswith("[]", at):
            shown.append("[]")
            at += 2
        elif name.startswith("[", at):
            end = name.find("]", at)
            digits = name[at + 1 : end] if end > at else ""
            if not (digits.isascii() and digits.isdigit()) or int(digits) > _MAX_PATH_INDEX:
                return None
            shown.append(f"[{int(digits)}]")
            at = end + 1
        else:
            return None
    return "".join(shown)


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
        #: 409, for a name Qdrant holds). A 5xx is that of a create whose
        #: commit Qdrant stopped waiting for, which it applies all the same
        #: unless ``applies_creates`` is False: answered at once, without
        #: waiting for the create to be applied. A 4xx is a refusal: nothing
        #: is applied.
        self.create_status = 200
        self.applies_creates = True
        #: Seconds between making a collection and answering its create with
        #: 200 or 409.
        self.create_answer_delay = 0.0
        #: The status a delete of a collection, or of a payload index, is
        #: answered with in place of 200. A 5xx is that of a delete whose
        #: commit Qdrant stopped waiting for: answered at once, and applied all
        #: the same. A 4xx is a refusal: nothing is deleted.
        self.delete_status = 200
        #: As ``create_status`` and the rest, for a payload index: the status a
        #: create is answered with in place of 200 -- a 5xx at once, and
        #: applied all the same unless ``applies_indexes`` is False; a 4xx a
        #: refusal, applied never --; the seconds between indexing the field
        #: and answering; what another gateway process does meanwhile, called
        #: with the collection's name.
        self.index_status = 200
        self.applies_indexes = True
        self.index_answer_delay = 0.0
        self.while_indexing: Callable[[str], None] | None = None
        #: Held while a create or a delete is applied, as Qdrant holds its
        #: ``collection_create_lock`` and a cluster commits them: one at a
        #: time, in the order taken.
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
        if rest == "/index" and method == "PUT":
            return await self._create_index(name, json.loads(data) if data else {})
        if rest.startswith("/index/") and method == "DELETE":
            return await self._drop_index(name, rest.removeprefix("/index/"))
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
        return None

    async def _create(self, name: str, data: bytes | None) -> tuple[int, bytes, str]:
        if not 1 <= len(name) <= 255 or any(char in _REFUSED_NAME_CHARS for char in name):
            return _error(422, f"Validation error in path parameters: collection name {name!r}")
        if 400 <= self.create_status < 500:
            # Refused: nothing is taken, so nothing is applied.
            return _error(self.create_status, f"Forbidden: collection `{name}` is not created")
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

    async def _create_index(self, name: str, index: dict[str, Any]) -> tuple[int, bytes, str]:
        """Answer a payload index create, applied in turn as a create of a collection is.

        Its field is read as Qdrant reads it (:func:`qdrant_field`); one that
        cannot be read is refused (400).
        """
        asked = index.get("field_name")
        field = qdrant_field(asked) if isinstance(asked, str) else None
        if field is None:
            return _error(400, f"Bad request: field_name {asked!r} is no path")
        if 400 <= self.index_status < 500:
            return _error(self.index_status, f"Forbidden: index `{field}` is not created")
        index = {**index, "field_name": field}
        applying = self._take(self._apply_index(name, index))
        if self.index_status != 200:
            await asyncio.sleep(0)
            return _error(
                self.index_status,
                "Service internal error: waiting for consensus operation commit failed",
            )
        held = await asyncio.shield(applying)
        if self.index_answer_delay:
            await asyncio.sleep(self.index_answer_delay)
        if not held:
            return _error(404, f"Not found: Collection `{name}` doesn't exist!")
        return _answer({"operation_id": 1, "status": "completed"})

    async def _apply_index(self, name: str, index: dict[str, Any]) -> bool:
        """Index a field of the collection unless ``applies_indexes`` is False.

        Returns whether the collection is held.
        """
        if self.while_indexing is not None:
            self.while_indexing(name)
        held = self.collections.get(name)
        if held is not None and self.applies_indexes:
            held["payload_schema"][index["field_name"]] = {"params": index.get("field_schema")}
        return held is not None

    async def _drop_index(self, name: str, field_name: str) -> tuple[int, bytes, str]:
        """Answer a drop of a payload index, applied in turn as an index create is.

        The field, from the drop's URL, is read as an index create's is
        (:func:`qdrant_field`); one that cannot be read is refused (400).
        """
        field = qdrant_field(field_name)
        if field is None:
            return _error(400, f"Bad request: field_name {field_name!r} is no path")
        if 400 <= self.delete_status < 500:
            return _error(self.delete_status, f"Forbidden: index `{field}` is not dropped")
        applying = self._take(self._apply_drop(name, field))
        if self.delete_status != 200:
            await asyncio.sleep(0)
            return _error(
                self.delete_status,
                "Service internal error: waiting for consensus operation commit failed",
            )
        if await asyncio.shield(applying):
            return _answer(True)
        return _error(404, f"Not found: Collection `{name}` doesn't exist!")

    async def _apply_drop(self, name: str, field_name: str) -> bool:
        """Drop the index of a field, if there is one; whether the collection is held."""
        held = self.collections.get(name)
        if held is not None:
            held["payload_schema"].pop(field_name, None)
        return held is not None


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
