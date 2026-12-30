"""Who the outbound limiter's fair queue counts a request against, on each surface.

Read at the adapter, in the context the limiter would read it in: every surface has
to have published the account by then, in the task that calls the upstream.
"""

from __future__ import annotations

import pytest

from serving.adapters.upstream_limiter import _current_caller
from tests.fixtures.embeddings_app import _build_app, _CapturingLogger, _FakeAdapter, _post
from tests.fixtures.experiments import (
    EXPERIMENT_ID,
    MODEL,
    Upstream,
    gateway,
    model_config,
    offer_experiments,
)

_USER = {
    "user_id": "user-1",
    "user_name": "Ann",
    "role": "free",
    "authenticated": True,
    "auth_key_hash": "key-hash",
    "is_admin": False,
}


class _Spy(Upstream):
    """An upstream that notes who each call is counted against."""

    async def _wait(self, messages, params):
        self.__dict__.setdefault("callers", []).append(_current_caller())
        await super()._wait(messages, params)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/chat/completions", {"messages": [{"role": "user", "content": "Hi"}]}),
        ("/v1/messages", {"max_tokens": 9, "messages": [{"role": "user", "content": "Hi"}]}),
        ("/v1/responses", {"input": "Hi"}),
    ],
)
async def test_a_request_counts_against_its_account_and_its_copy_does_not(
    monkeypatch, path, body, stream
):
    offer_experiments(monkeypatch)
    production = _Spy(model_config("prod"), text="A")
    candidate = _Spy(model_config("candidate"), text="B")
    app = await gateway(candidate, prod=production, user_ctx=_USER)
    try:
        response = await app.post(path, json_body={"model": MODEL, "stream": stream, **body})
        await app.shadows_end()
    finally:
        await app.close()

    assert response.status_code == 200
    assert production.callers == ["user_id:user-1"]
    assert candidate.callers == [f"experiment:{EXPERIMENT_ID}"]


async def test_embeddings_count_against_the_account_too(monkeypatch):
    adapter = _FakeAdapter(raises=RuntimeError("the answer does not matter"))
    callers = []
    embed = adapter.embeddings

    async def noting(*args, **kwargs):
        callers.append(_current_caller())
        return await embed(*args, **kwargs)

    monkeypatch.setattr(adapter, "embeddings", noting)
    await _post(_build_app(adapter, _CapturingLogger()), {"model": "emb-model", "input": "hello"})
    assert callers == ["user_id:user-emb"]
