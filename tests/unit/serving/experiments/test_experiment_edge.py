"""The copy point: which requests an experiment copies, when, and how their arms are paired.

Driven through the real routes of a test gateway (``tests.fixtures.experiments``)
whose ``chat-a`` users are served by ``prod`` while an experiment sends every
request's shadow to the weight-0 route ``candidate``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute, _IncludedRouter
from starlette.datastructures import Headers
from starlette.requests import Request

from serving.adapters.upstream_limiter import EngineDeclined
from serving.config.experiments import EXPERIMENTS_ENABLED_KEY
from serving.experiments import edge
from serving.experiments.context import ExperimentFork, is_shadow_request_id
from serving.experiments.edge import SURFACE_ATTRIBUTE, batch_copy
from serving.servers.concurrency import enforce_user_concurrency
from serving.surfaces.context import BatchAttribution, ClientOrigin
from serving.utils import context as req_ctx
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.experiments import (
    CALLER,
    CANDIDATE,
    EXPERIMENT_ID,
    MODEL,
    FakeSettings,
    Upstream,
    gateway,
    model_config,
    until,
)
from tests.fixtures.request_bodies import record_decodes, with_too_many_values

#: The routes an experiment copies, and the surface each serves.
COVERED = {
    "/v1/chat/completions": "chat",
    "/completion": "completions",
    "/v1/completions": "completions",
    "/v1/responses": "responses",
    "/v1/messages": "messages",
    "/anthropic/v1/messages": "messages",
}


@pytest.fixture(autouse=True)
def _auth_disabled(monkeypatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")


def _candidate(**kwargs) -> Upstream:
    return Upstream(model_config("candidate"), text="B answer", **kwargs)


def _routes(entries):
    for entry in entries:
        if isinstance(entry, _IncludedRouter):
            yield from entry.effective_route_contexts()
        elif isinstance(entry, APIRoute):
            yield entry


def test_every_covered_route_takes_its_copy_last_after_admission():
    from serving.servers.app import create_app

    seen: dict[str, str] = {}
    for route in _routes(create_app().routes):
        calls = [dependency.call for dependency in route.dependant.dependencies]
        copies = [call for call in calls if hasattr(call, SURFACE_ATTRIBUTE)]
        if route.path not in COVERED:
            assert copies == [], f"{route.path} takes a copy it is not covered for"
            continue
        assert "POST" in route.methods
        assert len(copies) == 1, route.path
        assert calls[-1] is copies[0], f"{route.path} resolves something after its copy"
        assert calls.index(enforce_user_concurrency) < len(calls) - 1
        assert route.dependant.dependencies[-1].scope == "request", route.path
        seen[route.path] = getattr(copies[0], SURFACE_ATTRIBUTE)
    assert seen == COVERED


@pytest.mark.parametrize(
    ("path", "body", "surface"),
    [
        ("/v1/chat/completions", {"messages": [{"role": "user", "content": "Hi"}]}, "chat"),
        (
            "/v1/chat/completions",
            {"messages": [{"role": "user", "content": "Hi"}], "stream": True},
            "chat",
        ),
        ("/completion", {"messages": [{"role": "user", "content": "Hi"}]}, "completions"),
        ("/v1/completions", {"prompt": "Once upon"}, "completions"),
        ("/v1/completions", {"prompt": "Once upon", "stream": True}, "completions"),
        ("/v1/responses", {"input": "Hi"}, "responses"),
        ("/v1/responses", {"input": "Hi", "stream": True}, "responses"),
    ],
)
async def test_a_sampled_request_is_answered_as_ever_and_paired_with_its_shadow(
    path, body, surface
):
    candidate = _candidate()
    gw = await gateway(candidate, user_ctx=CALLER)
    try:
        response = await gw.post(path, json_body={"model": MODEL, **body})
        assert response.status_code == 200, response.text
        assert "A answer" in response.text
        assert "B answer" not in response.text
        [row] = await gw.logged()
        await gw.shadows_end()
    finally:
        await gw.close()
    tag = row["metadata"]["experiment"]
    assert (tag["id"], tag["version"]) == (EXPERIMENT_ID, 1)
    assert is_shadow_request_id(tag["shadow_request_id"])
    # One row: the shadow logged none.
    assert len(gw.log_store.rows) == 1
    [call] = candidate.calls
    assert call["request_id"] == tag["shadow_request_id"]
    assert call["context"][req_ctx.SHADOW_RUN] == EXPERIMENT_ID
    [paired] = gw.store.merged().values()
    assert paired.shadow_request_id == tag["shadow_request_id"]
    assert paired.surface == surface
    assert paired.stream is bool(body.get("stream"))
    assert paired.primary_request_id == row["request_id"]
    assert paired.primary.status_code == 200
    assert paired.shadow.status == "ok", paired.shadow
    assert paired.shadow.endpoint_id == CANDIDATE
    assert paired.shadow.response_chars == len("B answer")
    assert paired.primary.response_chars == len("A answer")
    assert gw.runner.counts["shadowed"] == 1


async def test_nothing_is_copied_with_experiments_off():
    candidate = _candidate()
    settings = FakeSettings(**{EXPERIMENTS_ENABLED_KEY: False})
    gw = await gateway(candidate, settings=settings, user_ctx=CALLER)
    try:
        response = await gw.post()
        [row] = await gw.logged()
    finally:
        await gw.close()
    assert response.status_code == 200
    assert "experiment" not in (row.get("metadata") or {})
    assert candidate.calls == []
    assert gw.store.rows == []
    assert not gw.runner.counts


async def test_a_request_refused_at_admission_is_never_copied():
    candidate = _candidate()
    gw = await gateway(candidate, user_ctx=CALLER)

    async def refuse():
        raise HTTPException(status_code=429, detail="Too many concurrent requests")
        yield  # pragma: no cover

    gw.app.dependency_overrides[enforce_user_concurrency] = refuse
    try:
        response = await gw.post()
    finally:
        await gw.close()
    assert response.status_code == 429
    assert candidate.calls == []
    assert gw.store.rows == []
    assert not gw.runner.counts


@pytest.mark.parametrize(
    ("headers", "caller"),
    [
        ({"x-route-pin": "provider-prod"}, CALLER),
        ({"x-probe": "synthetic"}, {**CALLER, "role": "internal"}),
    ],
    ids=["pinned", "probe"],
)
async def test_a_pinned_request_or_a_probe_is_never_copied(headers, caller):
    candidate = _candidate()
    gw = await gateway(candidate, user_ctx=caller)
    try:
        response = await gw.post(headers=headers)
    finally:
        await gw.close()
    assert response.status_code == 200, response.text
    assert candidate.calls == []
    assert gw.store.rows == []
    assert not gw.runner.counts


@pytest.mark.parametrize(
    "content",
    [b"[1, 2]", b"{not json", b'{"messages": []}', b'{"model": 7, "messages": []}'],
    ids=["array", "invalid", "no-model", "model-not-a-string"],
)
async def test_a_body_naming_no_model_is_answered_as_before_and_never_copied(content):
    candidate = _candidate()
    gw = await gateway(candidate, user_ctx=CALLER)
    without = await gateway(
        _candidate(), settings=FakeSettings(**{EXPERIMENTS_ENABLED_KEY: False}), user_ctx=CALLER
    )
    try:
        response = await gw.post(content=content)
        expected = await without.post(content=content)
    finally:
        await gw.close()
        await without.close()
    assert (response.status_code, response.json()) == (expected.status_code, expected.json())
    assert response.status_code >= 400
    assert candidate.calls == []
    assert gw.store.rows == []
    assert not gw.runner.counts


@pytest.mark.parametrize("admission", ["gate", "skipped"])
@pytest.mark.parametrize("path", list(COVERED))
async def test_a_body_of_too_many_values_is_refused_undecoded_and_never_copied(
    path, admission, monkeypatch
):
    """The gate refuses it on its bytes; without the gate, the copy skips it and the handler refuses it."""
    candidate = _candidate()
    gw = await gateway(candidate, user_ctx=CALLER)
    if admission == "skipped":
        gw.app.dependency_overrides[enforce_user_concurrency] = lambda: None
    decoded = record_decodes(monkeypatch)
    content = with_too_many_values(
        {"model": MODEL, "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 8}
    )
    try:
        response = await gw.post(path, content=content)
    finally:
        await gw.close()
    assert response.status_code == 413
    assert response.json()["error"]["type"] == "request_too_large"
    assert decoded == []
    assert gw.prod.calls == []
    assert candidate.calls == []
    assert gw.store.rows == []
    assert not gw.runner.counts


async def test_the_legacy_completions_shadow_reads_the_prompt_as_it_was_sent():
    """The handler rewrites its cached body in place; the shadow parses the bytes sent."""
    candidate = _candidate()
    gw = await gateway(candidate, user_ctx=CALLER)
    try:
        response = await gw.post("/v1/completions", json_body={"model": MODEL, "prompt": "Once"})
        await gw.logged()
        await gw.shadows_end()
    finally:
        await gw.close()
    assert response.status_code == 200
    for upstream in (gw.prod, candidate):
        [message] = upstream.calls[0]["messages"]
        assert (message["role"], message["content"]) == ("user", "Once")


async def test_a_request_that_fails_without_a_row_is_paired_with_how_it_was_answered():
    candidate = _candidate()
    prod = Upstream(model_config("prod"), text="A answer", error=EngineDeclined("declined"))
    gw = await gateway(candidate, prod=prod, user_ctx=CALLER)
    try:
        response = await gw.post()
        await gw.shadows_end()
    finally:
        await gw.close()
    assert response.status_code == 503
    assert gw.log_store.rows == []
    [paired] = gw.store.merged().values()
    assert paired.primary.status_code == 503
    assert paired.primary.error.startswith("EngineDeclined")
    assert paired.primary_request_id is None
    assert paired.shadow.status == "ok"


async def test_a_client_that_leaves_still_lets_its_shadow_finish():
    prod_gate, candidate_gate = asyncio.Event(), asyncio.Event()
    candidate = _candidate(gate=candidate_gate)
    prod = Upstream(model_config("prod"), text="A answer", gate=prod_gate)
    gw = await gateway(candidate, prod=prod, user_ctx=CALLER)
    try:
        client = asyncio.create_task(gw.post())
        await until(lambda: bool(candidate.calls) and bool(prod.calls))
        client.cancel()
        with pytest.raises(asyncio.CancelledError):
            await client
        assert gw.runner.running, "the shadow left with its client"
        candidate_gate.set()
        await gw.shadows_end()
    finally:
        prod_gate.set()
        await gw.close()
    [paired] = gw.store.merged().values()
    assert paired.shadow.status == "ok"
    assert paired.shadow.endpoint_id == CANDIDATE


# -- batch items ------------------------------------------------------------------


class _Runner:
    """A runner that samples every item and records how each ended."""

    def __init__(self, *, fails: bool = False) -> None:
        self.fails = fails
        self.captures: list = []
        self.ended: list[tuple[ExperimentFork, object]] = []

    def watching(self) -> bool:
        return True

    async def capture(self, capture):
        if self.fails:
            raise RuntimeError("capture failed")
        self.captures.append(capture)
        return ExperimentFork(EXPERIMENT_ID, 1, f"shd_{len(self.captures)}")

    def primary_ended(self, fork, *, arm=None):
        self.ended.append((fork, arm))


def _origin() -> ClientOrigin:
    ip = ClientIpInfo(
        client_ip="unknown", peer_ip="", source="batch", trusted_proxy_headers=False, resolved=False
    )
    return ClientOrigin(
        resolve_ip=lambda: ip,
        user_agent=None,
        referer=None,
        route_path="/v1/batches",
        authorization_header=False,
        headers=Headers(),
    )


async def _item(runner, *, target: str = "chat", body=None, fail=None, timed_out=False):
    body = body if body is not None else {"model": MODEL, "messages": []}
    services = SimpleNamespace(experiment_runner=runner)
    with req_ctx.push(request_id="req_item"):
        async with batch_copy(
            services,
            target=target,
            body=body,
            raw_body=lambda: b'{"model": "chat-a", "messages": []}',
            origin=_origin(),
            user_ctx=CALLER,
            batch=BatchAttribution(batch_id="batch_1", item_id=3, attempt=1),
            timed_out=lambda: timed_out,
        ):
            fork = req_ctx.get().get(req_ctx.EXPERIMENT_FORK)
            if fail is not None:
                raise fail
            return fork


async def test_a_batch_item_is_copied_around_its_execution():
    runner = _Runner()
    fork = await _item(runner)
    [capture] = runner.captures
    assert (capture.surface, capture.batch.batch_id, capture.raw_body[:9]) == (
        "chat",
        "batch_1",
        b'{"model":',
    )
    # The item's rows carry the sample's mark.
    assert fork == ExperimentFork(EXPERIMENT_ID, 1, "shd_1")
    assert runner.ended == [(fork, None)]
    await _item(runner, target="responses")
    assert runner.captures[-1].surface == "responses"


async def test_only_chat_and_responses_items_naming_a_model_are_copied():
    runner = _Runner()
    assert await _item(runner, target="embeddings") is None
    assert await _item(runner, body={"messages": []}) is None
    assert runner.captures == []
    assert runner.ended == []
    # A copy that fails leaves the item as it was.
    assert await _item(_Runner(fails=True)) is None


async def test_a_batch_item_that_raised_or_was_abandoned_is_paired_with_how_it_ended():
    runner = _Runner()
    with pytest.raises(ValueError):
        await _item(runner, fail=ValueError("bad item"))
    [(_, arm)] = runner.ended
    assert arm.status_code == 500
    assert arm.error.startswith("ValueError")
    for timed_out, status in ((True, 504), (False, 499)):
        runner = _Runner()
        with pytest.raises(asyncio.CancelledError):
            await _item(runner, fail=asyncio.CancelledError(), timed_out=timed_out)
        [(_, arm)] = runner.ended
        assert arm.status_code == status


def test_the_batch_targets_copied_are_the_chat_shaped_ones():
    assert edge.BATCH_SURFACES == {"chat": "chat", "responses": "responses"}


# -- the copy's own read ----------------------------------------------------------


async def test_the_copy_leaves_a_body_of_too_many_values_undecoded(monkeypatch):
    """A body nothing decoded first is counted before the copy reads it, and not copied."""
    decoded = record_decodes(monkeypatch)
    body = with_too_many_values({"model": MODEL, "messages": []})
    delivered = False

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": [(b"content-type", b"application/json")],
        "query_string": b"",
    }
    runner = _Runner()
    assert await edge._take(runner, Request(scope, receive), CALLER, "chat", False) is None
    assert runner.captures == []
    assert decoded == []
