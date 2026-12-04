"""Where a request forks its copy for a mirror test, and what the copy can never change for it.

The first tests hold the fork to a spy, to pin what the request path hands it
and when it does not ask at all. The last ones run the real runner behind the
real request path, with a target that hangs or fails, and check that the
user's answer, row and routes are as they would be without mirroring.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import AllCircuitsOpenError, FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.batch.dispatch import dispatch_item
from serving.config.traffic_mirrors import MirrorTarget
from serving.mirroring.runner import TrafficMirror
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import compat, completions
from serving.servers.routers.completions_logging import CompletionsLogger
from tests.fixtures.traffic_mirror import FakeResolver, FakeResultStore, FakeSettings, running_test

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

MODEL = "chat-a"
TAG = {"test_id": "candidate-check", "mirror_request_id": "mir_0123"}


class _Adapter(BaseAdapter):
    """An upstream that answers with its own text, or waits first, or fails."""

    def __init__(
        self,
        config: ModelConfig,
        *,
        text: str,
        gate: asyncio.Event | None = None,
        error: BaseException | None = None,
    ) -> None:
        super().__init__(config)
        self.text = text
        self.gate = gate
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def _wait(self, params: dict[str, Any]) -> None:
        self.calls.append(params)
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        await self._wait(params)
        return self.format_response(content=self.text, model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        await self._wait(params)
        yield self.format_stream_chunk(self.text, self.config.id)
        yield self.format_stream_chunk("", self.config.id, finish_reason="stop")
        yield "data: [DONE]\n\n"


def _config(location: str, **overrides: Any) -> ModelConfig:
    values: dict[str, Any] = {
        "id": MODEL,
        "name": MODEL,
        "provider": f"provider-{location}",
        "base_url": f"https://{location}.example.test/v1",
        "api_key": f"sk-{location}",
        "endpoint_id": f"{MODEL}:{location}",
        "context_length": 8192,
        "max_output_length": 4096,
        "supported_params": ["temperature", "max_tokens"],
        "pricing": {"prompt": "1.0", "completion": "2.0"},
    }
    values.update(overrides)
    return ModelConfig(**values)


class _SpyMirror:
    """A mirror that records what the request path asks of it."""

    def __init__(
        self,
        *,
        watching: bool = True,
        tag: dict[str, Any] | None = None,
        error: BaseException | None = None,
        fork_error: BaseException | None = None,
    ) -> None:
        self.watching = watching
        self.tag = TAG if tag is None else tag
        self.error = error
        self.fork_error = fork_error
        self.watched: list[str] = []
        self.forks: list[Any] = []
        self.notes: list[tuple[str, dict[str, Any]]] = []

    def watches(self, model_id: str) -> bool:
        self.watched.append(model_id)
        if self.error is not None:
            raise self.error
        return self.watching

    def maybe_fork(self, request: Any) -> dict[str, Any] | None:
        self.forks.append(request)
        if self.fork_error is not None:
            raise self.fork_error
        return self.tag

    def note_primary_unlogged(self, request_id: str, **kwargs: Any) -> None:
        self.notes.append((request_id, kwargs))


#: The request loggers of the apps a test built, stopped when it ends.
_LOGGERS: list[CompletionsLogger] = []


@pytest.fixture(autouse=True)
async def _request_loggers_stopped():
    """Stop each app's request logger, so no row write is left pending past the test."""
    yield
    while _LOGGERS:
        await _LOGGERS.pop().stop(timeout=1.0)


def _app(router: Any, mirror: Any, *, db_logger: Any, log_store: Any) -> FastAPI:
    app = FastAPI(title="Traffic mirror fork test app")
    services = AppServices(router=router, db_logger=db_logger, log_store=log_store)
    services.traffic_mirror = mirror
    services.completions_logger = CompletionsLogger(log_store=log_store)
    _LOGGERS.append(services.completions_logger)
    app.state.services = services  # type: ignore[attr-defined]
    install_error_handlers(app)
    app.include_router(completions.router)
    app.include_router(compat.router)
    return app


def _router(*routes: tuple[BaseAdapter, float]) -> FixedRouter:
    router = FixedRouter()
    router.register_route(MODEL, list(routes))
    return router


async def _post(
    app: FastAPI,
    *,
    path: str = "/v1/chat/completions",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    payload: dict[str, Any] = {"model": MODEL, "messages": [{"role": "user", "content": "Hi"}]}
    payload.update(body or {})
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(path, json=payload, headers=headers or {})


async def _logged_rows(log_store: Any, *, count: int = 1, timeout: float = 2.0) -> list[dict]:
    """The ``api_logs`` rows written, once *count* of them are."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log_store.log_request.call_count >= count:
            break
        await asyncio.sleep(0.01)
    return [call.kwargs for call in log_store.log_request.call_args_list]


def _set_fields(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: value for key, value in m.items() if value is not None} for m in messages]


@pytest.fixture(autouse=True)
def _auth_disabled(monkeypatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")


# -- what the request path hands the fork --------------------------------------------


async def test_a_sampled_request_hands_the_fork_what_it_needs_and_logs_its_tag(
    mock_db_logger, mock_log_store
):
    prod = _Adapter(_config("prod"), text="A answer")
    spy = _SpyMirror()
    app = _app(_router((prod, 1.0)), spy, db_logger=mock_db_logger, log_store=mock_log_store)
    before = datetime.now(UTC)
    response = await _post(
        app, body={"temperature": 0.3}, headers={"X-Session-ID": "conversation-1"}
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "A answer"

    [row] = await _logged_rows(mock_log_store)
    assert row["metadata"]["traffic_mirror"] == TAG
    assert spy.watched == [MODEL]
    [fork] = spy.forks
    assert fork.request_id == row["request_id"]
    assert (fork.source_model, fork.surface, fork.stream, fork.source) == (
        MODEL,
        "chat",
        False,
        "interactive",
    )
    # The messages exactly as the user's router is given them.
    assert _set_fields(fork.messages) == [{"role": "user", "content": "Hi"}]
    assert fork.params["request_id"] == fork.request_id
    assert fork.params["temperature"] == 0.3
    assert "routing_options" not in fork.params
    assert (fork.user_id, fork.role) == ("anonymous", "admin")
    assert fork.session_id == "conversation-1"
    assert fork.required_modalities == frozenset()
    assert fork.primary_context["request_id"] == fork.request_id
    assert before.replace(microsecond=0) <= fork.received_at <= datetime.now(UTC)
    # The user's request ran as it would have: the router chose, the route answered.
    assert len(prod.calls) == 1


async def test_a_streamed_request_forks_a_streamed_copy(mock_db_logger, mock_log_store):
    prod = _Adapter(_config("prod"), text="A answer")
    spy = _SpyMirror()
    app = _app(_router((prod, 1.0)), spy, db_logger=mock_db_logger, log_store=mock_log_store)
    response = await _post(app, body={"stream": True})
    assert response.status_code == 200
    assert "A answer" in response.text
    [row] = await _logged_rows(mock_log_store)
    assert row["metadata"]["traffic_mirror"] == TAG
    [fork] = spy.forks
    assert fork.stream is True


async def test_a_legacy_completion_forks_as_the_completions_surface(mock_db_logger, mock_log_store):
    prod = _Adapter(_config("prod"), text="A answer")
    spy = _SpyMirror()
    app = _app(_router((prod, 1.0)), spy, db_logger=mock_db_logger, log_store=mock_log_store)
    response = await _post(app, path="/v1/completions", body={"prompt": "Once upon"})
    assert response.status_code == 200
    [fork] = spy.forks
    assert fork.surface == "completions"
    assert _set_fields(fork.messages) == [{"role": "user", "content": "Once upon"}]


async def test_a_request_no_test_watches_is_not_offered_to_the_fork(mock_db_logger, mock_log_store):
    spy = _SpyMirror(watching=False)
    app = _app(
        _router((_Adapter(_config("prod"), text="A answer"), 1.0)),
        spy,
        db_logger=mock_db_logger,
        log_store=mock_log_store,
    )
    assert (await _post(app)).status_code == 200
    [row] = await _logged_rows(mock_log_store)
    assert "traffic_mirror" not in row["metadata"]
    assert spy.forks == []


@pytest.mark.parametrize("case", ["pinned", "probe", "no_log_store"])
async def test_requests_that_are_never_copied(mock_db_logger, mock_log_store, monkeypatch, case):
    prod = _Adapter(_config("prod"), text="A answer")
    spy = _SpyMirror()
    headers: dict[str, str] = {}
    if case == "pinned":
        headers["X-Route-Pin"] = "provider-prod"
    elif case == "probe":
        # Honoured only for a caller who presented a key, which a deployment
        # without user auth never has.
        monkeypatch.setattr(completions, "is_trusted_probe_headers", lambda headers, ctx: True)
    app = _app(
        _router((prod, 1.0)),
        spy,
        db_logger=mock_db_logger,
        log_store=None if case == "no_log_store" else mock_log_store,
    )
    response = await _post(app, headers=headers)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "A answer"
    assert spy.watched == []
    assert spy.forks == []


@pytest.mark.parametrize("where", ["watches", "maybe_fork"])
async def test_a_fork_that_fails_leaves_the_request_alone(mock_db_logger, mock_log_store, where):
    failure = RuntimeError("the mirror broke")
    spy = _SpyMirror(error=failure) if where == "watches" else _SpyMirror(fork_error=failure)
    app = _app(
        _router((_Adapter(_config("prod"), text="A answer"), 1.0)),
        spy,
        db_logger=mock_db_logger,
        log_store=mock_log_store,
    )
    response = await _post(app)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "A answer"
    [row] = await _logged_rows(mock_log_store)
    assert "traffic_mirror" not in row["metadata"]


async def test_a_request_that_ends_without_a_row_gives_its_status_to_the_fork(
    mock_db_logger, mock_log_store
):
    class _Down(FixedRouter):
        async def chat_completion(self, model_id, messages, **params):
            raise AllCircuitsOpenError("every route is down")

    router = _Down()
    router.register_route(MODEL, [(_Adapter(_config("prod"), text="A answer"), 1.0)])
    spy = _SpyMirror()
    app = _app(router, spy, db_logger=mock_db_logger, log_store=mock_log_store)
    response = await _post(app)
    assert response.status_code == 503
    [fork] = spy.forks
    [(request_id, note)] = spy.notes
    assert request_id == fork.request_id
    assert note["status_code"] == 503
    assert "every route is down" in note["error"]


async def test_a_request_that_was_not_sampled_leaves_no_note(mock_db_logger, mock_log_store):
    class _Down(FixedRouter):
        async def chat_completion(self, model_id, messages, **params):
            raise AllCircuitsOpenError("every route is down")

    router = _Down()
    router.register_route(MODEL, [(_Adapter(_config("prod"), text="A answer"), 1.0)])
    spy = _SpyMirror(tag={})
    spy.tag = None  # the fork sampled nothing
    app = _app(router, spy, db_logger=mock_db_logger, log_store=mock_log_store)
    assert (await _post(app)).status_code == 503
    assert spy.notes == []


#: A batch's owner, as ``authenticate_stored_key`` gives the batch worker.
_BATCH_OWNER = {
    "user_id": "owner-1",
    "role": "internal",
    "authenticated": True,
    "is_admin": False,
    "disabled_models": [],
    "max_concurrent_requests": None,
    "auth_key_hash": "owner-key-hash",
}


def _batch_upstream() -> _Adapter:
    """An upstream that hangs, on a route batch work may use: the gateway's own server."""
    config = _config("own", base_url="http://localhost:9999/v1")
    return _Adapter(config, text="A answer", gate=asyncio.Event())


def _batch_item(app: FastAPI, *, timeout_s: float):
    return dispatch_item(
        app=app,
        services=app.state.services,
        user_ctx=dict(_BATCH_OWNER),
        body={"model": MODEL, "messages": [{"role": "user", "content": "Hi"}]},
        batch_id="batch-t",
        timeout_s=timeout_s,
    )


async def test_a_batch_item_cut_off_at_its_deadline_gives_the_fork_a_504(
    mock_db_logger, mock_log_store
):
    upstream = _batch_upstream()
    spy = _SpyMirror()
    app = _app(_router((upstream, 1.0)), spy, db_logger=mock_db_logger, log_store=mock_log_store)

    result = await _batch_item(app, timeout_s=0.2)

    assert result.status_code == 504
    [fork] = spy.forks
    assert fork.source == "batch"
    [(request_id, note)] = spy.notes
    assert request_id == fork.request_id
    assert note["status_code"] == 504
    assert "deadline" in note["error"]
    # The batch worker settles the attempt; no row is logged for it here.
    mock_log_store.log_request.assert_not_awaited()


async def test_a_batch_item_cancelled_before_its_deadline_gives_the_fork_a_499(
    mock_db_logger, mock_log_store
):
    upstream = _batch_upstream()
    spy = _SpyMirror()
    app = _app(_router((upstream, 1.0)), spy, db_logger=mock_db_logger, log_store=mock_log_store)
    item = asyncio.create_task(_batch_item(app, timeout_s=60.0))
    for _ in range(200):
        if upstream.calls:
            break
        await asyncio.sleep(0.01)
    assert upstream.calls

    # As the batch scheduler cancels an item still running when it stops.
    item.cancel()
    with pytest.raises(asyncio.CancelledError):
        await item

    [fork] = spy.forks
    [(request_id, note)] = spy.notes
    assert request_id == fork.request_id
    assert note["status_code"] == 499
    mock_log_store.log_request.assert_not_awaited()


# -- what a copy never changes for the user ---------------------------------------------


async def _mirrored(
    candidate: _Adapter, *, db_logger: Any, log_store: Any
) -> tuple[FastAPI, TrafficMirror, FakeResultStore, FixedRouter, _Adapter]:
    """The real runner behind the real request path: ``prod`` serves, ``candidate`` gets copies."""
    prod = _Adapter(_config("prod"), text="A answer")
    router = _router((prod, 1.0), (candidate, 0.0))
    store = FakeResultStore()
    test = running_test(
        target=MirrorTarget(mode="route", model=MODEL, route_id=f"{MODEL}:candidate")
    )
    mirror = TrafficMirror(
        resolver=FakeResolver(test), store=store, runtime_settings=FakeSettings(), router=router
    )
    await mirror.start()
    await mirror.refresh_inventory()
    app = _app(router, mirror, db_logger=db_logger, log_store=log_store)
    app.state.services.completions_logger.set_log_observer(mirror.observe_log)
    return app, mirror, store, router, prod


@pytest.mark.parametrize("stream", [False, True])
async def test_a_hanging_copy_never_holds_up_the_users_answer(
    mock_db_logger, mock_log_store, stream
):
    gate = asyncio.Event()  # never set: the candidate never answers
    candidate = _Adapter(_config("candidate"), text="B answer", gate=gate)
    app, mirror, store, router, prod = await _mirrored(
        candidate, db_logger=mock_db_logger, log_store=mock_log_store
    )
    try:
        response = await asyncio.wait_for(_post(app, body={"stream": stream}), timeout=10)
        assert response.status_code == 200
        assert "A answer" in response.text
        assert "B answer" not in response.text
        [row] = await _logged_rows(mock_log_store)
        tag = row["metadata"]["traffic_mirror"]
        assert set(tag) == {"test_id", "mirror_request_id"}
        # The copy is still waiting on its target while the user has their answer.
        assert mirror.handoff_report()["running"] == 1
        assert [call["request_id"] for call in candidate.calls] == [tag["mirror_request_id"]]
        assert len(prod.calls) == 1
    finally:
        await mirror.stop(grace_s=0)
    # One api_logs row: the user's. The copy writes none.
    assert mock_log_store.log_request.call_count == 1
    [paired] = store.merged().values()
    assert paired.primary.status_code == 200
    assert (paired.mirror.status, paired.mirror.error_class) == ("cancelled", "shutdown")
    # No router chose the candidate: its health was never recorded.
    assert router.endpoint_health_registry.circuit_state(f"{MODEL}:candidate") is None


async def test_a_failing_copy_changes_nothing_for_the_user_or_their_routes(
    mock_db_logger, mock_log_store
):
    error = aiohttp.ClientResponseError(None, (), status=503, message="candidate down")
    candidate = _Adapter(_config("candidate"), text="B answer", error=error)
    app, mirror, store, router, _prod = await _mirrored(
        candidate, db_logger=mock_db_logger, log_store=mock_log_store
    )
    try:
        responses = [await _post(app) for _ in range(3)]
        assert [response.status_code for response in responses] == [200, 200, 200]
        assert {r.json()["choices"][0]["message"]["content"] for r in responses} == {"A answer"}
        await _logged_rows(mock_log_store, count=3)
        if mirror.running:
            await asyncio.wait(mirror.running, timeout=5)
    finally:
        await mirror.stop()
    assert mock_log_store.log_request.call_count == 3
    # The first copy failed; the target was then backed off, and the rest declined.
    assert len(candidate.calls) == 1
    rows = sorted(store.merged().values(), key=lambda row: row.created_at)
    assert rows[0].mirror.error_class == "http_503"
    assert [row.decline_reason for row in rows[1:]] == ["backoff", "backoff"]
    assert all(row.primary.status_code == 200 for row in rows)
    assert router.endpoint_health_registry.circuit_state(f"{MODEL}:candidate") is None
    assert router.endpoint_health_registry.circuit_state(f"{MODEL}:prod") in (None, "closed")
