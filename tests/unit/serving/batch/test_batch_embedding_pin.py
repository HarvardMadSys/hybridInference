"""An embeddings batch item runs on the model it was admitted for (issue #1690, T9).

Admission records an embeddings item under its adapter's ``config.id``; the
worker then pins the stored body's ``model`` to that id, and the execution
looks the adapter up by it in ``embedding_adapters``. That only works while
every adapter the registry stores is reachable under its own ``config.id`` --
whatever name (canonical or alias) the caller used, whatever the route's
``provider_model_id``, and for a fallback chain as well. And because the alias
is never resolved again, an alias remapped after admission does not move the
item to another model, and a model removed after admission fails as an
unknown model without reaching any upstream.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from serving.batch.dispatch import dispatch_item
from serving.batch.scheduler import BatchScheduler
from tests.fixtures.batch_targets import (
    EMBED,
    EMBED_ALIAS,
    _admit_embedding,
    _Embedder,
    _increments,
    _owner,
    _setup,
)


def _pinned(item_body: dict, canonical: str) -> dict:
    """The body the worker dispatches: the stored one, pinned to the admitted id."""
    entry = SimpleNamespace(model_id=canonical)
    return BatchScheduler._dispatch_body(None, {"request": item_body}, entry, "embeddings")


async def _run(services, app, body: dict):
    return await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=body,
        batch_id="batch-pin",
        target="embeddings",
    )


async def test_an_alias_remapped_after_admission_does_not_move_the_item():
    app, services, _upstream, original = _setup()
    canonical, _problem = await _admit_embedding(services, model=EMBED_ALIAS)
    # An admin points the alias at another model before the item runs.
    other = _Embedder()
    services.embedding_adapters[EMBED_ALIAS] = other

    result = await _run(services, app, _pinned({"model": EMBED_ALIAS, "input": "x"}, canonical))

    assert result.error is None, result
    assert len(original.calls) == 1
    assert other.calls == []


@pytest.mark.parametrize("used", [EMBED, EMBED_ALIAS])
async def test_a_model_removed_after_admission_fails_unknown_without_upstream(used):
    app, services, _upstream, embedder = _setup()
    canonical, _problem = await _admit_embedding(services, model=used)
    # The model is gone; an alias of it is still registered.
    del services.embedding_adapters[EMBED]
    del services.router.embedding_routes[EMBED]

    result = await _run(services, app, _pinned({"model": used, "input": "x"}, canonical))

    assert (result.status_code, result.retryable) == (404, False), result
    assert result.error["code"] == "model_not_found"
    assert result.cost_status == "not_billed"
    assert embedder.calls == []
    assert await _increments(services) == []
