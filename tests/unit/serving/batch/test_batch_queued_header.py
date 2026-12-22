"""X-FI-Batch-Queued: whether a batch item's model has other items queued.

The proxy in front of an on-demand GPU job reads it to stop the job once the
model's batch work has run out. The batch dispatch publishes the flag in the
attempt's request scope, and the OpenAI-compatible adapter sends it to on-demand
routes alone.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import BATCH_QUEUED_HEADER, OpenAICompatAdapter
from serving.batch.dispatch import dispatch_item
from serving.utils import context as req_ctx
from tests.fixtures.batch_dispatch import _body, _owner, _setup, _Upstream


def _adapter(*, on_demand: bool) -> OpenAICompatAdapter:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="llm-jp-4.1-33b-thinking",
            name="LLM-jp",
            provider="vllm",
            base_url="http://mock.local/v1",
            provider_model_id="llm-jp/llm-jp-4.1-33b-thinking",
            on_demand=on_demand,
        )
    )
    adapter.http = MagicMock()
    return adapter


@pytest.fixture(autouse=True)
def _clean_scope():
    req_ctx.set({})
    yield
    req_ctx.set({})


@pytest.mark.parametrize(("queued", "value"), [(True, "1"), (False, "0")])
def test_an_on_demand_route_is_told_whether_items_are_queued(queued, value):
    req_ctx.set({req_ctx.BATCH_MORE_QUEUED: queued})

    assert _adapter(on_demand=True)._build_headers()[BATCH_QUEUED_HEADER] == value


def test_any_other_route_is_never_told():
    req_ctx.set({req_ctx.BATCH_MORE_QUEUED: False})

    assert BATCH_QUEUED_HEADER not in _adapter(on_demand=False)._build_headers()


@pytest.mark.parametrize(
    "scope", [{}, {req_ctx.BATCH_MORE_QUEUED: None}, {req_ctx.BATCH_MORE_QUEUED: 0}]
)
def test_a_request_that_is_not_a_batch_item_carries_no_header(scope):
    req_ctx.set(scope)

    assert BATCH_QUEUED_HEADER not in _adapter(on_demand=True)._build_headers()


def test_the_scope_does_not_outlive_a_request():
    assert req_ctx.BATCH_MORE_QUEUED in req_ctx.REQUEST_SCOPED_KEYS


@pytest.mark.parametrize("queued", [True, False])
async def test_the_dispatch_publishes_the_flag_in_the_attempts_scope(queued):
    upstream = _Upstream()
    app, services = _setup(upstream)

    await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_body(),
        batch_id="batch_q",
        more_queued=queued,
    )

    assert upstream.calls[0]["ctx"][req_ctx.BATCH_MORE_QUEUED] is queued
    # Nothing leaked back into the caller's context.
    assert req_ctx.BATCH_MORE_QUEUED not in req_ctx.get()


async def test_the_dispatch_publishes_nothing_without_a_flag():
    upstream = _Upstream()
    app, services = _setup(upstream)

    await dispatch_item(
        app=app, services=services, user_ctx=_owner(), body=_body(), batch_id="batch_q"
    )

    assert req_ctx.BATCH_MORE_QUEUED not in upstream.calls[0]["ctx"]
