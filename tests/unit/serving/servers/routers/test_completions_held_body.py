"""A chat or Responses request holds no copy of its body while it is served.

The request kept the body's bytes and its decoded value, and the log row's
payload every field the request sent, for as long as the stream ran: three
free accounts' streams with a pad of values in their bodies held 1.3 GiB. A
pad the chat request schema does not read held as much, wherever it was: in a
field the log row counts as conversation, under a field the request reads, or
in a field a Responses stream echoes. And until the upstream started its
answer, which can take minutes, the route handlers held the whole body.
"""

from __future__ import annotations

import asyncio
import gc
import json
import sys
import time
import types
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.protocols.request_limits import MAX_RESPONSE_FORMAT_CHARS
from serving.protocols.responses_translator import responses_input_to_messages
from serving.servers.auth import verify_api_key
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import compat, completions, responses
from serving.servers.routers.completions_logging import CompletionsLogger

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.unit

PATH = "/v1/chat/completions"
RESPONSES = "/v1/responses"
#: The pad's length: a list of this length is the pad, whatever holds it.
PAD = 100_003
HI = [{"role": "user", "content": "hi"}]


class _HeldStream(BaseAdapter):
    """Streams one chunk, then waits for the test to release the rest."""

    def __init__(self, cfg: ModelConfig) -> None:
        super().__init__(cfg)
        self.release = asyncio.Event()

    async def chat_completion(self, messages, **params):
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(self, messages, **params):
        yield self.format_stream_chunk(model=self.config.id, content="o")
        await self.release.wait()
        yield self.format_stream_chunk(model=self.config.id, content="k", finish_reason="stop")


class _SlowToStart(BaseAdapter):
    """Waits for the test before it answers, or sends a stream's first chunk.

    An engine route, so it serves ``/v1/completions`` too.
    """

    serves_text_completions = True

    def __init__(self, cfg: ModelConfig) -> None:
        super().__init__(cfg)
        self.release = asyncio.Event()
        self.waiting = 0

    async def chat_completion(self, messages, **params):
        self.waiting += 1
        await self.release.wait()
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(self, messages, **params):
        self.waiting += 1
        await self.release.wait()
        yield self.format_stream_chunk(model=self.config.id, content="o")
        yield self.format_stream_chunk(model=self.config.id, content="k", finish_reason="stop")


class _Streaming:
    """The application, and an event set once a response has sent its first bytes."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.started = asyncio.Event()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async def watched(message: dict[str, Any]) -> None:
            await send(message)
            if message["type"] == "http.response.body" and message.get("body"):
                self.started.set()

        await self.app(scope, receive, watched)


def _serving(
    adapter: BaseAdapter, responses_store: Any = None
) -> tuple[FastAPI, MagicMock, CompletionsLogger]:
    """The chat, compatibility and Responses routes, and their log writer, serving *adapter*."""
    router = FixedRouter()
    router.register_route(adapter.config.id, [(adapter, 1.0)])
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    writer = CompletionsLogger(log_store=log_store)
    app = FastAPI()
    install_error_handlers(app)
    app.state.services = AppServices(
        router=router,
        log_store=log_store,
        completions_logger=writer,
        responses_store=responses_store,
    )
    app.include_router(completions.router)
    app.include_router(compat.router)
    app.include_router(responses.router)

    async def anonymous() -> dict[str, Any]:
        return {
            "user_id": "anonymous",
            "user_name": None,
            "authenticated": False,
            "quota_remaining_cost_usd": float("inf"),
        }

    app.dependency_overrides[verify_api_key] = anonymous
    return app, log_store, writer


def _model(model_id: str = "held") -> ModelConfig:
    return ModelConfig(id=model_id, name=model_id, provider="test", base_url="http://test")


@pytest.fixture
def only_new_objects():
    """Have the collector skip every object made before the test: the pads are made in it.

    The whole gateway is in the heap, and walking it takes most of a second. A
    pad or a request a test finds is itself new, whatever old object holds it.
    Not for :func:`_texts`, which finds a string only through its holder.
    """
    gc.freeze()
    yield
    gc.unfreeze()


@pytest.fixture
async def held(only_new_objects, monkeypatch: pytest.MonkeyPatch):
    """The routes, their concurrency gate and log writer, and a model whose stream waits."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    adapter = _HeldStream(_model())
    app, log_store, writer = _serving(adapter)
    yield _Streaming(app), adapter, log_store
    await writer.stop(timeout=1)


@pytest.fixture
async def slow_to_start(only_new_objects, monkeypatch: pytest.MonkeyPatch):
    """The routes, and a model that waits before it answers or starts a stream."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    adapter = _SlowToStart(_model())
    app, _log_store, writer = _serving(adapter)
    yield app, adapter
    await writer.stop(timeout=1)


def _pads(length: int = PAD) -> int:
    return sum(1 for value in gc.get_objects() if type(value) is list and len(value) == length)


def _requests_holding_a_body() -> int:
    return sum(
        1
        for value in gc.get_objects()
        if isinstance(value, Request)
        and (value.__dict__.get("_body") or value.__dict__.get("_json") is not None)
    )


def _with_pad(body: dict[str, Any], where: str) -> dict[str, Any]:
    """*body* with the pad at *where*: a field, or a dotted path into one (``messages.0.pad``)."""
    *path, name = where.split(".")
    node: Any = body
    for step in path:
        node = node[int(step)] if isinstance(node, list) else node.setdefault(step, {})
    node[name] = [0] * PAD
    return body


async def _held_while_streaming(app: Any, adapter: _HeldStream, path: str, body: dict) -> tuple:
    """Post *body* and count, while its stream is held, the pads alive and the requests holding one."""
    content = json.dumps(body).encode()
    body.clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        stream = asyncio.create_task(
            client.post(path, content=content, headers={"content-type": "application/json"})
        )
        # Streaming, its first chunk sent, and waiting for the model's next.
        await asyncio.wait_for(app.started.wait(), 10)
        gc.collect()
        pads, requests = _pads(), _requests_holding_a_body()
        adapter.release.set()
        response = await stream
    return response, pads, requests


async def _row(log_store: MagicMock) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while not log_store.log_request.await_count:
        assert time.monotonic() < deadline, "no row was written"
        await asyncio.sleep(0.02)
    return log_store.log_request.call_args.kwargs


@pytest.mark.parametrize(
    "where",
    [
        "pad",
        # Fields the row keeps as conversation on other surfaces; chat reads none.
        "system",
        # Under fields the request reads, which ignores what they hold besides.
        "messages.0.pad",
        "response_format.pad",
    ],
)
async def test_a_held_stream_keeps_no_copy_of_its_body(held, where: str) -> None:
    app, adapter, log_store = held
    body = {"model": "held", "stream": True, "messages": [dict(HI[0])]}
    if where == "response_format.pad":
        body["response_format"] = {"type": "text"}

    response, pads, requests = await _held_while_streaming(
        app, adapter, PATH, _with_pad(body, where)
    )

    assert response.status_code == 200
    assert '"content": "o"' in response.text or '"content":"o"' in response.text
    assert requests == 0
    assert pads == 0
    # The row keeps the conversation, in its prompt column, and is marked as
    # cut, as it would have been.
    row = await _row(log_store)
    assert [message["content"] for message in row["prompt"]] == ["hi"]
    assert set(row["request_payload"]) <= {"model", "stream", "messages_extra"}
    assert row["request_payload"]["model"] == "held"
    assert row["metadata"]["payload_truncated"] is True


@pytest.mark.parametrize(
    ("where", "field"),
    [
        ("text.format.pad", "text"),
        ("text.verbosity", "text"),
        ("reasoning.pad", "reasoning"),
        ("reasoning.summary", "reasoning"),
        ("tools.0.pad", "tools"),
        ("tools.1.pad", "tools"),
        ("tool_choice.pad", "tool_choice"),
        ("pad", None),
        ("client_metadata.pad", None),
    ],
)
async def test_a_held_responses_stream_keeps_no_copy_of_its_body(
    held, where: str, field: str | None
) -> None:
    """What a Responses stream echoes is held, and only within its bound."""
    app, adapter, _log_store = held
    body = {
        "model": "held",
        "stream": True,
        "store": False,
        "input": "hi",
        "text": {"format": {"type": "json_schema", "name": "n", "schema": {"type": "object"}}},
        "reasoning": {"effort": "low"},
        "tools": [
            {"type": "function", "name": "f", "parameters": {"type": "object"}},
            {"type": "web_search"},
        ],
        "tool_choice": {"type": "function", "name": "f"},
        "client_metadata": {},
    }

    response, pads, requests = await _held_while_streaming(
        app, adapter, RESPONSES, _with_pad(body, where)
    )

    assert response.status_code == 200
    assert "response.completed" in response.text
    assert requests == 0
    assert pads == 0
    completed = json.loads(
        next(
            line.removeprefix("data: ")
            for line in response.text.splitlines()
            if line.startswith("data: ") and '"response.completed"' in line
        )
    )["response"]
    # What the API defines is echoed; a padded value is echoed as if not sent.
    assert completed["text"]["format"] == {
        "type": "json_schema",
        "name": "n",
        "schema": {"type": "object"},
    }
    assert completed["tools"][0] == {
        "type": "function",
        "name": "f",
        "parameters": {"type": "object"},
    }
    if field != "tools":
        assert completed["tools"][1] == {"type": "web_search"}
    if field != "reasoning":
        assert completed["reasoning"] == {"effort": "low"}
    if field != "tool_choice":
        assert completed["tool_choice"] == {"type": "function", "name": "f"}
    else:
        assert completed["tool_choice"] == "auto"


@pytest.mark.parametrize(
    "fields",
    [
        lambda: {"truncation": "x" * 100},
        lambda: {"truncation": [0] * PAD},
        lambda: {"metadata": {"pad": [0] * PAD}},
        lambda: {"metadata": {"k": "v" * 513}},
        lambda: {"metadata": {"k" * 65: "v"}},
        lambda: {"metadata": {f"k{i}": "v" for i in range(17)}},
        lambda: {"metadata": [0]},
    ],
)
async def test_a_responses_request_whose_echo_the_api_does_not_define_is_refused(
    held, fields: Callable[[], dict[str, Any]]
) -> None:
    app, adapter, _log_store = held
    adapter.release.set()
    field = next(iter(fields()))
    body = {"model": "held", "stream": True, "store": False, "input": "hi", **fields()}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(RESPONSES, json=body)

    assert response.status_code == 400
    assert field in response.json()["error"]["message"]


async def test_a_responses_echo_the_api_defines_is_echoed_as_sent(held) -> None:
    app, adapter, _log_store = held
    adapter.release.set()
    metadata = {f"k{i}": "v" * 512 for i in range(15)} | {"k" * 64: "v"}
    body = {
        "model": "held",
        "store": False,
        "input": "hi",
        "metadata": metadata,
        "truncation": "auto",
        "text": {"format": {"type": "text"}, "verbosity": "low"},
        "reasoning": {"effort": "low", "summary": "auto"},
        "parallel_tool_calls": False,
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(RESPONSES, json=body)

    assert response.status_code == 200
    answer = response.json()
    for field in ("metadata", "truncation", "text", "reasoning", "parallel_tool_calls"):
        assert answer[field] == body[field]


async def test_a_held_stream_keeps_a_small_field_it_does_not_read(held) -> None:
    """Only what the row would drop goes: a field it keeps is kept, and the row is not cut."""
    app, adapter, log_store = held
    adapter.release.set()
    body = {"model": "held", "stream": True, "messages": HI, "user_tag": "a" * 100}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(PATH, json=body)

    assert response.status_code == 200
    row = await _row(log_store)
    assert row["request_payload"]["user_tag"] == "a" * 100
    assert not (row.get("metadata") or {}).get("payload_truncated")


@pytest.mark.parametrize("stream", [True, False], ids=["before-its-first-chunk", "not-streamed"])
@pytest.mark.parametrize(
    ("path", "fields", "where"),
    [
        (PATH, {"messages": HI}, "system"),
        (PATH, {"messages": HI}, "messages.0.pad"),
        ("/completion", {"messages": HI}, "input"),
        ("/v1/completions", {"prompt": "hi"}, "pad"),
        (RESPONSES, {"input": "hi", "reasoning": {"effort": "low"}}, "reasoning.pad"),
        (RESPONSES, {"input": "hi"}, "client_metadata.pad"),
        # A hosted tool's type, which the route drops and names in a warning.
        (RESPONSES, {"input": "hi", "tools": [{"type": "web_search"}]}, "tools.0.type"),
    ],
)
async def test_a_request_waiting_for_its_upstream_keeps_no_copy_of_its_body(
    slow_to_start, path: str, fields: dict[str, Any], where: str, stream: bool
) -> None:
    """An upstream can take minutes to start its answer; the body is not held meanwhile."""
    app, adapter = slow_to_start
    body = {"model": "held", "stream": stream, "store": False, **json.loads(json.dumps(fields))}
    content = json.dumps(_with_pad(body, where)).encode()
    body.clear()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        posted = asyncio.create_task(
            client.post(path, content=content, headers={"content-type": "application/json"})
        )
        deadline = time.monotonic() + 10
        while not adapter.waiting and not posted.done():
            assert time.monotonic() < deadline, "the upstream was not called"
            await asyncio.sleep(0.01)
        gc.collect()
        pads, requests = _pads(), _requests_holding_a_body()
        adapter.release.set()
        response = await posted

    assert response.status_code == 200, response.text
    assert requests == 0
    assert pads == 0


#: A pad past the size ``response_format`` may take: each zero counts five characters.
_FORMAT_PAD = MAX_RESPONSE_FORMAT_CHARS // 4


@pytest.mark.parametrize(
    ("path", "fields", "where", "refusal"),
    [
        # Options a route that does not take them drops: before they were
        # bounded, a stream held each of these pads for its whole life.
        (PATH, {"reasoning_effort": "low"}, "reasoning_effort", "reasoning_effort: String"),
        (PATH, {"stop": ["\n"]}, "stop.0", "stop: A stop sequence"),
        (PATH, {"thinking": {"type": "enabled"}}, "thinking.pad", "thinking: Value"),
        (PATH, {"tool_choice": {"type": "function"}}, "tool_choice.pad", "tool_choice: Value"),
        (PATH, {"tool_choice": "auto"}, "tool_choice", "tool_choice: Value"),
        (
            PATH,
            {"response_format": {"type": "json_schema", "json_schema": {"name": "n"}}},
            "response_format.json_schema.pad",
            "response_format: Value",
        ),
        (
            PATH,
            {"response_format": {"type": "json_object", "schema": {"type": "object"}}},
            "response_format.schema.pad",
            "response_format: Value",
        ),
        # The same options as a Responses request names them.
        (
            RESPONSES,
            {"reasoning": {"effort": "low"}},
            "reasoning.effort",
            "reasoning_effort: String",
        ),
        (
            RESPONSES,
            {"tool_choice": {"type": "allowed_tools"}},
            "tool_choice.pad",
            "tool_choice: Value",
        ),
        (
            RESPONSES,
            {"text": {"format": {"type": "json_schema", "name": "n", "schema": {}}}},
            "text.format.schema.pad",
            "response_format: Value",
        ),
    ],
)
async def test_an_option_past_its_bound_is_refused_before_it_is_served(
    slow_to_start, path: str, fields: dict[str, Any], where: str, refusal: str
) -> None:
    """Refused with 400 before anything is dispatched, and nothing of the body is kept."""
    app, adapter = slow_to_start
    body = {"model": "held", "stream": True, "store": False, **json.loads(json.dumps(fields))}
    if "messages" not in body and path == PATH:
        body["messages"] = [dict(HI[0])]
    if path == RESPONSES:
        body["input"] = "hi"
    *steps, name = where.split(".")
    node: Any = body
    for step in steps:
        node = node[int(step)] if isinstance(node, list) else node[step]
    length = _FORMAT_PAD if "schema" in where else PAD
    if isinstance(node, list):
        node[int(name)] = "x" * length
    elif name == "pad":
        node[name] = [0] * length
    else:
        node[name] = "x" * length
    content = json.dumps(body).encode()
    body.clear()
    node = None

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        posted = asyncio.create_task(
            client.post(path, content=content, headers={"content-type": "application/json"})
        )
        deadline = time.monotonic() + 10
        while not adapter.waiting and not posted.done():
            assert time.monotonic() < deadline, "the request was neither refused nor served"
            await asyncio.sleep(0.01)
        dispatched = adapter.waiting
        adapter.release.set()
        response = await posted
    gc.collect()

    assert dispatched == 0
    assert response.status_code == 400, response.text[:300]
    assert refusal in response.json()["error"]["message"]
    assert _pads(length) == 0
    assert _requests_holding_a_body() == 0


# --- a Responses turn's system text ------------------------------------------

#: A text pad's length: a string at least this long is the pad, or holds it.
TEXT_PAD = 1_000_003
_TEXT_PLACEHOLDER = "TEXT-PAD"
_PAD_TEXT_JSON = b'"' + b"a" * TEXT_PAD + b'"'


def _texts(length: int = TEXT_PAD) -> dict[int, str]:
    """The strings of at least *length* characters that something the collector sees holds, by id.

    The collector does not track a string, nor a dict or tuple of nothing but
    strings and numbers, so each is found among what the tracked objects refer
    to, and then what those untracked containers refer to. When ``gc.freeze()``
    is active (``only_new_objects``), ``gc.get_objects()`` walks only objects
    allocated since the freeze (~thousands instead of millions), and we also
    seed first-party module globals (``serving.*`` / ``routing.*``) and any
    frozen containers reachable from them so leaks into pre-existing module
    caches are still caught. A held request's coroutines are suspended, and
    what their frames hold is read through them. Not read: a frame object,
    which may be one running now, and a coroutine or generator running now,
    since a running frame's stack may still name what it has freed; and a
    module, whose names are in a dict read on its own: ``_asyncio``'s also
    names the iterators it freed to reuse them, and a reference to one would
    free it twice.
    """
    gc.collect()
    found: dict[int, str] = {}
    tracked = gc.get_objects()
    # Judged by type first: the heap is many objects of a few types.
    unusual = {kind for kind in set(map(type, tracked)) if issubclass(kind, _SOMETIMES_UNREAD)}
    holders = [value for value in tracked if type(value) not in unusual or not _unread(value)]
    seen: set[int] = {id(value) for value in holders}
    del tracked
    # Include first-party module dicts so leaks into pre-existing module globals
    # or caches are caught even when the rest of the heap is frozen.
    for name, module in list(sys.modules.items()):
        if isinstance(module, types.ModuleType) and name.startswith(("serving", "routing")):
            mod_dict = module.__dict__
            if id(mod_dict) not in seen:
                seen.add(id(mod_dict))
                holders.append(mod_dict)
    # A batch per call: one object at a time took several times as long.
    start = 0
    while start < len(holders):
        batch = holders[start : start + 1_000]
        start += len(batch)
        for value in gc.get_referents(*batch):
            kind = type(value)
            if kind is str:
                if len(value) >= length:
                    found[id(value)] = value
            elif kind in _CONTAINERS and id(value) not in seen:
                seen.add(id(value))
                holders.append(value)
    return found


_CONTAINERS = frozenset({dict, list, tuple, set})
_SOMETIMES_UNREAD = (
    types.FrameType,
    types.ModuleType,
    types.CoroutineType,
    types.GeneratorType,
    types.AsyncGeneratorType,
)


def _unread(holder: object) -> bool:
    return (
        isinstance(holder, types.FrameType | types.ModuleType)
        or (isinstance(holder, types.CoroutineType) and holder.cr_running)
        or (isinstance(holder, types.GeneratorType) and holder.gi_running)
        or (isinstance(holder, types.AsyncGeneratorType) and holder.ag_running)
    )


def _padded(body: dict[str, Any]) -> bytes:
    """*body* as JSON, each placeholder string in it the text pad."""
    return json.dumps(body).encode().replace(json.dumps(_TEXT_PLACEHOLDER).encode(), _PAD_TEXT_JSON)


class _StoredTurns:
    """A response store that keeps each turn as the JSON the real one writes, and one turn before."""

    persist_enabled = True

    def __init__(self, prior: list[dict[str, Any]]) -> None:
        self.saved: dict[str, bytes] = {}
        self.prior = _padded(prior)  # as bytes: a string here would be one more

    async def save(self, *, response_id: str, response: dict, messages: list, **_: Any) -> None:
        self.saved[response_id] = json.dumps({"response": response, "messages": messages}).encode()

    async def get_conversation(self, response_id: str, *, user_id: str) -> tuple[bytes, int] | None:
        return (self.prior, len(self.prior)) if response_id == "resp_prior" else None


_DEVELOPER = {"role": "developer", "content": "Use tools."}
_PRIOR = [
    {"role": "system", "content": _TEXT_PLACEHOLDER},
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": "ok"},
]


#: Each way a turn's system text comes in more than one part.
_JOINED: dict[str, dict[str, Any]] = {
    # Agent clients send instructions with a developer item: one string
    # joins both, and the echo and a stored turn held each besides.
    "instructions-developer": {
        "instructions": _TEXT_PLACEHOLDER,
        "input": [_DEVELOPER, HI[0]],
    },
    "instructions-system": {
        "instructions": _TEXT_PLACEHOLDER,
        "input": [{"type": "message", "role": "system", "content": "x"}, HI[0]],
    },
    "two-developer": {
        "input": [{"role": "developer", "content": _TEXT_PLACEHOLDER}, _DEVELOPER, HI[0]]
    },
    "parts": {
        "instructions": "Be brief.",
        "input": [
            {
                "role": "developer",
                "content": [
                    {"type": "input_text", "text": _TEXT_PLACEHOLDER},
                    {"type": "input_text", "text": "x"},
                ],
            },
            HI[0],
        ],
    },
    # A stored turn's system item, joined with this turn's instructions.
    "prior-turn": {
        "instructions": "Be brief.",
        "previous_response_id": "resp_prior",
        "input": "again",
    },
}


@pytest.mark.parametrize(
    ("shape", "stream", "store"),
    [
        # Each shape streamed and not, stored in one of the two.
        pytest.param(
            shape,
            stream,
            store,
            id=f"{shape}-{'before-its-first-chunk' if stream else 'not-streamed'}"
            f"-{'stored' if store else 'not-stored'}",
        )
        for place, shape in enumerate(_JOINED)
        for stream, store in ((True, place % 2 == 0), (False, place % 2 == 1))
    ],
)
async def test_a_responses_request_holds_its_joined_system_text_once(
    only_new_objects, monkeypatch: pytest.MonkeyPatch, shape: str, stream: bool, store: bool
) -> None:
    """The chat request joins a turn's system text into one string, and nothing else copies it.

    Held before the upstream answers, the request holds one string as long as
    the pad, and its answer echoes the instructions, and the stored turn keeps
    the conversation, as they were sent.
    """
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    adapter = _SlowToStart(_model())
    turns = _StoredTurns(_PRIOR)
    app, _log_store, writer = _serving(adapter, responses_store=turns)
    content = _padded({"model": "held", "stream": stream, "store": store, **_JOINED[shape]})
    # Long strings that tests run earlier in this process left alive are not
    # this request's. Held here, none of them is freed and its id reused.
    before = _texts()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        posted = asyncio.create_task(
            client.post(RESPONSES, content=content, headers={"content-type": "application/json"})
        )
        deadline = time.monotonic() + 10
        while not adapter.waiting and not posted.done():
            assert time.monotonic() < deadline, "the upstream was not called"
            await asyncio.sleep(0.01)
        texts = len(_texts().keys() - before.keys())
        adapter.release.set()
        response = await posted
    await writer.stop(timeout=1)

    assert response.status_code == 200, response.text[:300]
    assert texts == 1
    sent = json.loads(content)
    if stream:
        answer = json.loads(
            next(
                line.removeprefix("data: ")
                for line in response.text.splitlines()
                if line.startswith("data: ") and '"response.completed"' in line
            )
        )["response"]
    else:
        answer = response.json()
    assert answer["instructions"] == sent.get("instructions")
    if not store:
        assert turns.saved == {}
        return
    stored = json.loads(turns.saved[answer["id"]])
    prior = json.loads(turns.prior) if "previous_response_id" in sent else []
    conversation = prior + responses_input_to_messages(sent["input"])
    assert stored["messages"][:-1] == conversation
    assert stored["messages"][-1]["role"] == "assistant"
    assert stored["response"]["instructions"] == sent.get("instructions")
