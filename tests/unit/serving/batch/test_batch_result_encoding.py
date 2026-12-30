"""A batch item's answer leaves the dispatch as the JSON text its item stores.

The decoded answer and the copy the route's response model serializes are
several times the size of that text -- tens of megabytes for a long completion
with ``top_logprobs`` -- and a burst of finished items waiting for the database
held all of them at once (staging, 2026-12-23: the backend was OOM-killed at
5-6 GB). So the dispatch encodes the answer once, the store writes that text as
it would have written the decoded answer, and the item's request-log row keeps
no second copy of the logprobs, which its batch item stores.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import gc
import json
import weakref
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from serving.batch import dispatch
from serving.batch.dispatch import dispatch_item
from serving.storage import batch_store
from serving.storage.batch_store import BatchStore, EncodedResponse, encode_response
from tests.fixtures.batch_dispatch import _body, _owner, _setup, _Upstream

if TYPE_CHECKING:
    from fastapi import FastAPI

    from serving.servers.deps import AppServices

#: Text past Latin-1 and past the BMP, which the stored JSON escapes.
_TEXT = "答えは「はい」です 🙂"
_TOKENS = ["答え", "は", "「", "はい", "」", "です", " 🙂"]


class _Tracked(dict):
    """A dict a weak reference can follow, which a plain dict cannot."""


def _entry(token: str) -> dict[str, Any]:
    return {"token": token, "logprob": -0.25, "bytes": list(token.encode())}


def _logprobs(tokens: list[str]) -> _Tracked:
    return _Tracked(
        content=[
            {**_entry(token), "top_logprobs": [_entry(token), _entry("x")]} for token in tokens
        ]
    )


class _LogprobsUpstream(_Upstream):
    """Answers with per-token logprobs and keeps a weak reference to each answer's."""

    def __init__(self, tokens: list[str] = _TOKENS) -> None:
        super().__init__()
        self.tokens = tokens
        self.logprobs: list[weakref.ref[_Tracked]] = []

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> Any:
        answer = await super().chat_completion(messages, **params)
        answer["choices"][0]["message"]["content"] = "".join(self.tokens)
        logprobs = _logprobs(self.tokens)
        self.logprobs.append(weakref.ref(logprobs))
        answer["choices"][0]["logprobs"] = logprobs
        return answer


async def _dispatch(app: FastAPI, services: AppServices) -> dispatch.DispatchResult:
    return await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_body(logprobs=True, top_logprobs=1),
        batch_id="batch_encoding",
    )


async def _logged_row(services: AppServices) -> dict[str, Any]:
    for _ in range(200):
        if services.log_store.log_request.await_count:
            return services.log_store.log_request.await_args.kwargs
        await asyncio.sleep(0.001)
    raise AssertionError("no request log row was written")


async def test_only_the_stored_text_outlives_the_dispatch_while_its_row_waits():
    upstream = _LogprobsUpstream()
    app, services = _setup(upstream)
    writing, release = asyncio.Event(), asyncio.Event()

    async def slow_write(**row: Any) -> None:
        writing.set()
        await release.wait()

    # The row's write waits, as it does behind a busy database: the queued row
    # must not be what keeps the answer alive.
    services.log_store.log_request = AsyncMock(side_effect=slow_write)
    try:
        result = await _dispatch(app, services)
        await asyncio.wait_for(writing.wait(), timeout=5)
        gc.collect()

        assert result.error is None, result
        assert isinstance(result.response, EncodedResponse)
        assert upstream.logprobs[0]() is None, "the decoded answer outlived the dispatch"
        stored = json.loads(result.response.text)
        assert stored["choices"][0]["message"]["content"] == _TEXT
        assert [e["token"] for e in stored["choices"][0]["logprobs"]["content"]] == _TOKENS
        assert result.usage == stored["usage"]
    finally:
        release.set()


async def test_a_batch_items_row_keeps_its_answer_without_the_logprobs():
    app, services = _setup(_LogprobsUpstream())

    result = await _dispatch(app, services)

    row = await _logged_row(services)
    marker = {"omitted": "logprobs", "tokens": len(_TOKENS)}
    assert row["response"]["choices"][0]["logprobs"] == marker
    assert row["unfiltered_response"]["choices"][0]["logprobs"] == marker
    assert row["response"]["choices"][0]["message"]["content"] == _TEXT
    # The item itself stores them.
    assert json.loads(result.response.text)["choices"][0]["logprobs"]["content"]


class _Conn:
    """The statements of one completion, answered for an item still under its claim."""

    def __init__(self) -> None:
        self.completed: tuple[Any, ...] | None = None

    @contextlib.asynccontextmanager
    async def transaction(self):
        yield

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return "batch_1"  # the item's batch

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if sql == batch_store._LOCK_ITEM_BATCH_SQL:
            return {"id": "batch_1", "status": "in_progress", "user_id": "owner-1"}
        if "pg_column_size" in sql:
            return {"stored": 0, "spent": False}
        return None  # the batch's phase: nothing to settle

    async def execute(self, sql: str, *args: Any) -> str:
        if sql == batch_store._COMPLETE_ITEM_SQL:
            self.completed = args
        return "UPDATE 1"


class _Pool:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn

    @contextlib.asynccontextmanager
    async def acquire(self):
        yield self.conn


async def _store(response: Any, **limits: Any) -> tuple[str, str | None]:
    """The status and ``response`` column one completion writes for *response*."""
    conn = _Conn()
    recorded = await BatchStore(_Pool(conn)).complete_item(
        item_id=1,
        worker_id="worker-1",
        attempt=1,
        response=response,
        error=None,
        status_code=200,
        **limits,
    )
    assert recorded and conn.completed is not None
    # (item_id, worker_id, attempt, status, response, error, ...)
    return conn.completed[3], conn.completed[4]


@pytest.mark.parametrize(
    "tokens",
    [_TOKENS, [*_TOKENS[:3], "a\x00b", *_TOKENS[3:]]],
    ids=["non-ascii", "with-a-nul"],
)
async def test_the_stored_text_is_what_the_decoded_answer_stored(monkeypatch, tokens):
    """The bytes written are those the worker's decoded answer was written as before."""
    handed: list[dict[str, Any]] = []
    real = dispatch.encode_response

    def recording(value: dict[str, Any]) -> EncodedResponse:
        handed.append(copy.deepcopy(value))  # what the worker used to hand the store
        return real(value)

    monkeypatch.setattr(dispatch, "encode_response", recording)
    app, services = _setup(_LogprobsUpstream(tokens))

    result = await _dispatch(app, services)

    assert result.error is None, result
    before = await _store(handed[0], max_batch_result_bytes=1 << 30)
    after = await _store(result.response, max_batch_result_bytes=1 << 30)
    assert after == before
    assert after[0] == "completed"
    assert batch_store._load_json(after[1]) == handed[0]


async def test_the_size_limit_counts_the_same_bytes_either_way():
    answer = {"choices": [{"message": {"content": _TEXT}, "logprobs": _logprobs(_TOKENS)}]}
    size = len(batch_store._dump_json(answer).encode("utf-8"))

    for response in (answer, encode_response(answer)):
        assert (await _store(response, max_result_bytes=size))[0] == "completed"
        status, stored = await _store(response, max_result_bytes=size - 1)
        assert (status, stored) == ("failed", None)


async def test_a_text_that_is_not_ascii_is_counted_in_utf8():
    text = json.dumps({"content": _TEXT}, ensure_ascii=False)
    response = EncodedResponse(text)

    assert (await _store(response, max_result_bytes=len(text.encode("utf-8"))))[0] == "completed"
    assert (await _store(response, max_result_bytes=len(text)))[0] == "failed"
