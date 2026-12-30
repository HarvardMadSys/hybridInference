"""dispatch_item on every target, through the real protocol executions.

Each target runs the execution its online route calls; only the upstream
adapters are stand-ins. What is held here: no target builds a ``Request`` or
calls a route handler, each target's own billing point charges exactly once and
the attempt observes exactly that charge, an error an execution answers with
(rather than raises) is read by its status, a Messages item never reaches an
adapter that would drop one of its parameters, and an embeddings item is held
to the model's access gate (role, visibility override, the owner's denylist, a
missing gate) at admission and at dispatch.

The trailing block repeats the through-the-real-dispatch checks under a
synthetic CNY accounting policy at a deliberately non-1 rate: each target's
execution charges the ledger once in native currency, the attempt observer sees
the true USD equivalent of exactly that charge, and the USD-only ledger function
is never used.
"""

from __future__ import annotations

import asyncio
import json
import sys
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from serving import accounting
from serving.accounting import AccountingPolicy
from serving.adapters.base import UsageInfo
from serving.adapters.upstream_limiter import EngineDeclined, UpstreamSaturated
from serving.batch import dispatch
from serving.batch.dispatch import dispatch_item
from serving.exceptions import UpstreamRequestTimedOut, mark_lost_answer
from tests.fixtures.batch_targets import (
    _BODIES,
    EMBED,
    EMBED_ALIAS,
    PRICING,
    _admit_embedding,
    _Embedder,
    _increments,
    _logged,
    _owner,
    _setup,
    _Upstream,
)
from tests.fixtures.cost_increments import written_costs

if TYPE_CHECKING:
    from fastapi import FastAPI

    from serving.servers.deps import AppServices

# A free model: a real, resolvable price of zero (distinct from unknown).
ZERO_PRICING = dict.fromkeys(PRICING, "0")
# 100 prompt + 50 completion tokens at $1/$2 per million.
CHAT_COST = 100 * 1.00 / 1_000_000 + 50 * 2.00 / 1_000_000
# 1000 prompt tokens at $1 per million.
EMBED_COST = 1000 * 1.00 / 1_000_000
# Synthetic, deliberately non-1 rate: these tests exist to prove the two
# units are distinct and that the batch observer sees USD.
CNY_RATE = Decimal("7.25")
TARGETS = ["chat", "embeddings", "messages", "responses"]


@pytest.mark.parametrize("target", ["chat", "embeddings", "messages", "responses"])
async def test_each_target_is_billed_once_and_the_attempt_sees_that_charge(target):
    app, services, upstream, embedder = _setup()

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="batch-t",
        target=target,
        item_id=7,
        attempt=2,
        protocol_profile="2023-06-01" if target == "messages" else None,
    )

    assert result.error is None, result
    increments = await _increments(services)
    assert len(increments) == 1, f"{target} was charged {len(increments)} times"
    assert result.cost_status == "billed"
    assert result.cost_usd == pytest.approx(increments[0])
    if target == "embeddings":
        assert result.cost_usd == pytest.approx(1000 * 1.00 / 1_000_000)
        assert len(embedder.calls) == 1
    else:
        assert result.cost_usd == pytest.approx(CHAT_COST)
        assert len(upstream.calls) == 1
    row = await _logged(services)
    assert row["metadata"]["batch_job_id"] == "batch-t"
    assert (row["metadata"]["batch_item_id"], row["metadata"]["batch_attempt"]) == (7, 2)
    assert result.request_id == row["request_id"]


def _model_queued_answer(retry_after: float) -> BaseException:
    """The upstream's "model queued" 503, as ``serving.http`` raises it."""
    from serving.exceptions import UpstreamModelQueued

    error = UpstreamModelQueued(
        request_info=MagicMock(), history=(), status=503, message="Service Unavailable"
    )
    error.retry_after = retry_after
    error.error_body = (
        '{"error": {"message": "the model is queued on the cluster, waiting for a GPU.",'
        ' "type": "model_queued", "code": "model_queued"}}'
    )
    return error


@pytest.mark.parametrize("status", [401, 402])
@pytest.mark.parametrize("target", ["chat", "messages", "responses"])
async def test_an_upstream_refusing_the_gateways_account_is_retried_on_every_target(target, status):
    # The model's provider refused the operator's account (a revoked provider
    # key, no credit): never the owner's key, which authenticated. Chat and
    # Responses failed every request of the batch at once (`forbidden` or
    # `invalid_request`), which retry-failed never copies; now each is a
    # retryable upstream error, so a batch outlives the account being fixed.
    from unittest.mock import MagicMock

    import aiohttp

    app, services, upstream, _ = _setup()

    async def refuse(messages: list[dict[str, Any]], **params: Any) -> dict:
        upstream.calls.append({"messages": messages, "params": params})
        raise aiohttp.ClientResponseError(
            request_info=MagicMock(), history=(), status=status, message="Unauthorized"
        )

    upstream.chat_completion = refuse  # type: ignore[method-assign]

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="batch-auth",
        target=target,
        protocol_profile="2023-06-01" if target == "messages" else None,
    )

    assert len(upstream.calls) == 1
    assert (result.status_code, result.error["code"]) == (502, "upstream_error"), result.error
    assert result.retryable is True
    # A refusal the provider answered: nothing ran, so nothing may have been charged.
    assert result.cost_status == "not_billed"


def _answer(status: int) -> BaseException:
    """A provider's error answer, as ``serving.http`` raises it."""
    return aiohttp.ClientResponseError(
        request_info=MagicMock(), history=(), status=status, message="no"
    )


def _fail_over(services: AppServices, upstream: _Upstream, errors: list[BaseException]) -> None:
    """Give the chat model a route per error; the attempts fail with them in order."""
    routes = [upstream, *(_Upstream() for _ in errors[1:])]
    remaining = iter(errors)

    async def fail(messages: list[dict[str, Any]], **params: Any) -> dict:
        upstream.calls.append({"messages": messages, "params": params})
        raise next(remaining)

    for index, route in enumerate(routes):
        route.config.endpoint_id = f"route-{index}"
        route.chat_completion = fail  # type: ignore[method-assign]
    services.router.register_route(upstream.config.id, [(route, 1.0) for route in routes])


async def _dispatch_failing_over(target: str, errors: list[BaseException]) -> Any:
    app, services, upstream, _ = _setup()
    _fail_over(services, upstream, errors)
    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="batch-fallback",
        target=target,
    )
    assert len(upstream.calls) == len(errors)
    return result


@pytest.mark.parametrize("first", ["refused-account", "model-queued"])
@pytest.mark.parametrize("target", ["chat", "responses"])
async def test_a_fallbacks_refusal_of_the_request_is_not_read_as_the_primarys_failure(
    target, first
):
    # The router reports the fallback's 400, which no retry changes. Python
    # chains the primary's failure to it as context; that attempt is over.
    primary = _answer(401) if first == "refused-account" else _model_queued_answer(600.0)

    result = await _dispatch_failing_over(target, [primary, _answer(400)])

    assert (result.status_code, result.error["code"]) == (400, "invalid_request"), result.error
    assert result.retryable is False
    assert result.requeue_after is None
    assert result.cost_status == "not_billed"


@pytest.mark.parametrize("target", ["chat", "responses"])
async def test_a_final_request_refusal_does_not_hide_a_lost_attempt(target):
    # The final provider tells us not to retry. It cannot tell us whether
    # the provider whose answer was lost charged for its attempt.
    result = await _dispatch_failing_over(target, [_answer(401), _answer(504), _answer(400)])

    assert (result.status_code, result.retryable) == (400, False)
    assert result.cost_status == "unknown"
    assert result.cost_usd is None


@pytest.mark.parametrize(
    ("first", "cost"),
    [
        (UpstreamSaturated(), "not_billed"),
        (EngineDeclined("declined_at_cutoff"), "not_billed"),
        (aiohttp.ConnectionTimeoutError(), "not_billed"),
        (UpstreamRequestTimedOut(request_info=MagicMock(), history=(), status=504), "unknown"),
    ],
    ids=["no-slot", "declined", "connect-timeout", "generation-timeout"],
)
async def test_only_a_timeout_after_dispatch_can_cost_money_before_a_refusal(first, cost):
    result = await _dispatch_failing_over("chat", [first, _answer(400)])

    assert (result.status_code, result.retryable, result.cost_status) == (400, False, cost)


@pytest.mark.parametrize(
    "connect_error",
    [
        aiohttp.ClientConnectorDNSError(MagicMock(), OSError("DNS failure")),
        aiohttp.ClientConnectorCertificateError(MagicMock(), ValueError("certificate rejected")),
    ],
    ids=["dns", "certificate"],
)
async def test_a_failed_connection_cannot_cost_money_before_a_refusal(connect_error):
    # The router serializes failed attempts. Key rotation sees the exception itself.
    fallback = await _dispatch_failing_over("chat", [connect_error, _answer(400)])
    assert (fallback.status_code, fallback.cost_status) == (400, "not_billed")

    refusal = _answer(400)
    mark_lost_answer(refusal, [connect_error])
    rotated = await _dispatch_failing_over("chat", [refusal])
    assert (rotated.status_code, rotated.cost_status) == (400, "not_billed")


async def test_an_account_refusal_after_a_lost_attempt_keeps_its_cost_unknown():
    # The primary's 401 is what the item reports, but the fallback's timeout
    # may have been charged.
    result = await _dispatch_failing_over("chat", [_answer(401), _answer(504)])

    assert (result.status_code, result.error["code"]) == (502, "upstream_error"), result.error
    assert result.cost_status == "unknown"


@pytest.mark.parametrize("target", ["messages", "responses"])
async def test_a_connection_that_timed_out_opening_is_retried_not_timed_out(target):
    # ``aiohttp.ConnectionTimeoutError`` is a ``TimeoutError`` too, but nothing
    # was sent: the item is retried, not failed at once as one whose generation
    # ran past its limit. The chat target is in test_batch_dispatch.py.
    import aiohttp

    app, services, upstream, _ = _setup()

    async def unreachable(messages: list[dict[str, Any]], **params: Any) -> dict:
        raise aiohttp.ConnectionTimeoutError("Connection timeout to host")

    upstream.chat_completion = unreachable  # type: ignore[method-assign]

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="batch-connect",
        target=target,
        protocol_profile="2023-06-01" if target == "messages" else None,
    )

    assert result.error["code"] == "upstream_error"
    assert result.timed_out is False
    assert result.retryable is True


@pytest.mark.parametrize("status", [401, 402])
async def test_an_embedding_provider_refusing_the_gateways_account_is_retried(status):
    # The same refusal on the embeddings target, which relays the provider's
    # status as "Embedding service error".
    from unittest.mock import MagicMock

    import aiohttp

    app, services, _, embedder = _setup()

    async def refuse(inputs: Any, **params: Any) -> dict:
        embedder.calls.append(inputs)
        raise aiohttp.ClientResponseError(
            request_info=MagicMock(), history=(), status=status, message="Unauthorized"
        )

    embedder.embeddings = refuse  # type: ignore[method-assign]

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES["embeddings"],
        batch_id="batch-auth",
        target="embeddings",
        protocol_profile=None,
    )

    assert len(embedder.calls) == 1
    assert (result.status_code, result.error["code"]) == (502, "upstream_error"), result.error
    assert result.retryable is True
    assert result.cost_status == "not_billed"


def _two_key_route(upstream: _Upstream, errors: list[BaseException]) -> Any:
    """A route that tries a second key when the first one fails, with *errors* in order."""
    from dataclasses import replace

    from serving.adapters.openai_compat import OpenAICompatAdapter

    route = OpenAICompatAdapter(
        replace(upstream.config, api_keys=["first-key", "second-key"], endpoint_id="two-keys")
    )
    route.http = AsyncMock()
    route.http.json_post.side_effect = errors
    return route


@pytest.mark.parametrize("target", ["chat", "messages"])
@pytest.mark.parametrize(
    ("first", "cost_status"),
    [
        (lambda: _answer(504), "unknown"),
        (TimeoutError, "unknown"),
        (lambda: _answer(401), "not_billed"),
    ],
    ids=["504", "timeout", "401"],
)
async def test_a_key_lost_before_the_account_refusal_keeps_the_cost_unknown(
    target, first, cost_status
):
    # Only the last key's 401 is raised, but the first key's call may have been charged.
    app, services, upstream, _ = _setup()
    route = _two_key_route(upstream, [first(), _answer(401)])
    services.router.register_route(upstream.config.id, [(route, 1.0)])

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="batch-keys",
        target=target,
        protocol_profile="2023-06-01" if target == "messages" else None,
    )

    assert route.http.json_post.await_count == 2
    assert (result.status_code, result.error["code"]) == (502, "upstream_error"), result.error
    assert result.cost_status == cost_status


@pytest.mark.parametrize("two_keys_first", [True, False])
async def test_a_key_lost_on_another_route_keeps_the_cost_unknown(two_keys_first):
    # Both routes end on a 401, whichever is tried first and reported.
    app, services, upstream, _ = _setup()
    route = _two_key_route(upstream, [_answer(504), _answer(401)])
    upstream.chat_completion = AsyncMock(side_effect=_answer(401))  # type: ignore[method-assign]
    first, second = (route, upstream) if two_keys_first else (upstream, route)
    services.router.register_route(upstream.config.id, [(first, 1.0), (second, 1e-9)])

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES["chat"],
        batch_id="batch-keys",
        target="chat",
    )

    assert (route.http.json_post.await_count, upstream.chat_completion.await_count) == (2, 1)
    assert result.error["code"] == "upstream_error", result.error
    assert result.cost_status == "unknown"


async def test_an_embedding_refusal_after_a_lost_attempt_keeps_its_cost_unknown():
    from serving.servers.embedding_fallback import FallbackEmbeddingAdapter

    app, services, _, _ = _setup()
    backends = [_Embedder(), _Embedder()]
    for backend, error in zip(backends, [TimeoutError(), _answer(401)], strict=True):
        backend.embeddings = AsyncMock(side_effect=error)  # type: ignore[method-assign]
    services.embedding_adapters[EMBED] = FallbackEmbeddingAdapter(backends)

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES["embeddings"],
        batch_id="batch-auth",
        target="embeddings",
    )

    assert (result.status_code, result.error["code"]) == (502, "upstream_error"), result.error
    assert result.cost_status == "unknown"


@pytest.mark.parametrize("target", ["chat", "messages", "responses", "embeddings"])
async def test_a_providers_403_stays_final_on_every_target(target):
    # Providers also answer 403 to one request (content policy, a safety
    # block, a region), which no retry changes: it fails the request at once on
    # every target. The Messages surface answers it as 502 for its SDK, which
    # retried such a request until the batch's window closed.
    from unittest.mock import MagicMock

    import aiohttp

    app, services, upstream, embedder = _setup()

    def refusal() -> aiohttp.ClientResponseError:
        return aiohttp.ClientResponseError(
            request_info=MagicMock(), history=(), status=403, message="Forbidden"
        )

    async def refuse_chat(messages: list[dict[str, Any]], **params: Any) -> dict:
        raise refusal()

    async def refuse_embedding(inputs: Any, **params: Any) -> dict:
        raise refusal()

    upstream.chat_completion = refuse_chat  # type: ignore[method-assign]
    embedder.embeddings = refuse_embedding  # type: ignore[method-assign]

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="batch-403",
        target=target,
        protocol_profile="2023-06-01" if target == "messages" else None,
    )

    assert (result.status_code, result.error["code"]) == (403, "forbidden"), result.error
    assert result.retryable is False


async def test_the_gateways_own_refusal_stays_final():
    # A 403 the gateway itself answers (the owner may not use the model) is the
    # owner's to fix: it fails the request at once, as before.
    from fastapi import HTTPException

    app, services, upstream, _ = _setup()

    async def refuse(messages: list[dict[str, Any]], **params: Any) -> dict:
        raise HTTPException(403, "Model access denied")

    upstream.chat_completion = refuse  # type: ignore[method-assign]

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES["chat"],
        batch_id="batch-auth",
        target="chat",
        protocol_profile=None,
    )

    assert (result.status_code, result.error["code"]) == (403, "forbidden"), result.error
    assert result.retryable is False


@pytest.mark.parametrize("target", ["chat", "messages", "responses"])
async def test_a_model_queued_answer_requeues_the_item_on_every_generative_target(target):
    # Waiting for capacity spends no attempt on any target. The Messages surface
    # answers an upstream failure with a value rather than raising, and once
    # dropped the signal: its items failed as service_unavailable, spent an
    # attempt each and counted toward the model's failure streak.
    app, services, upstream, _ = _setup()

    async def queued(messages: list[dict[str, Any]], **params: Any) -> dict:
        upstream.calls.append({"messages": messages, "params": params})
        raise _model_queued_answer(600.0)

    upstream.chat_completion = queued  # type: ignore[method-assign]

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="batch-q",
        target=target,
        protocol_profile="2023-06-01" if target == "messages" else None,
    )

    assert len(upstream.calls) == 1
    assert result.status_code == 503
    assert result.error["code"] == "model_queued", result.error
    assert result.requeue_after == 600.0
    assert result.retryable is True
    assert result.cost_status == "not_billed"


async def test_the_targets_answer_in_their_own_shapes():
    app, services, _upstream, _embedder = _setup()

    async def run(target: str) -> dict[str, Any]:
        result = await dispatch_item(
            app=app,
            services=services,
            user_ctx=_owner(),
            body=_BODIES[target],
            batch_id="b",
            target=target,
        )
        assert result.error is None, result
        return json.loads(result.response.text)

    assert (await run("chat"))["object"] == "chat.completion"
    assert (await run("embeddings"))["data"][0]["embedding"] == [0.1, 0.2]
    message = await run("messages")
    assert (message["type"], message["role"]) == ("message", "assistant")
    response = await run("responses")
    assert (response["object"], response["store"]) == ("response", False)


@pytest.mark.parametrize("target", ["chat", "messages", "responses"])
async def test_a_prompt_cache_hit_reaches_the_batch_as_cached_input(target):
    # Each target reports the hit in its own shape; the batch reads it from any.
    app, services, upstream, _embedder = _setup()
    upstream.usage = UsageInfo(
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
        cache_read_tokens=40,
        cache_read_reported=True,
    )
    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="b",
        target=target,
    )
    assert result.error is None, result
    assert (result.prompt_tokens, result.cached_tokens) == (100, 40)


async def test_usage_silent_about_caching_leaves_cached_input_unknown():
    app, services, _upstream, _embedder = _setup()
    result = await dispatch_item(
        app=app, services=services, user_ctx=_owner(), body=_BODIES["chat"], batch_id="b"
    )
    assert result.error is None, result
    assert result.cached_tokens is None


# -- embeddings: the access gate holds on the batch path --------------------------


class _Visibility:
    """A runtime visibility override for the canonical embedding model."""

    def __init__(self, role: str) -> None:
        self._role = role
        self.asked: list[str] = []

    async def get_effective_required_role(self, model_id: str, default_role: str) -> str:
        self.asked.append(model_id)
        return self._role if model_id == EMBED else default_role


async def _embed(services: AppServices, app: FastAPI, *, model: str = EMBED, **owner: Any):
    return await dispatch_item(
        app=app,
        services=services,
        user_ctx={**_owner(), **owner},
        body={"model": model, "input": "hello"},
        batch_id="b",
        target="embeddings",
    )


async def _assert_refused_before_upstream(result, services: AppServices, embedder: _Embedder):
    # Refused exactly as an unknown model, and nothing ran or was charged.
    assert (result.status_code, result.retryable) == (404, False), result
    assert result.error["code"] == "model_not_found"
    assert result.response is None
    assert result.cost_status == "not_billed"
    assert embedder.calls == []
    assert await _increments(services) == []


@pytest.mark.parametrize("model", [EMBED, EMBED_ALIAS])
async def test_an_allowed_embedding_item_runs_by_canonical_id_or_alias(model):
    app, services, _upstream, embedder = _setup(embed_role="pro")

    result = await _embed(services, app, model=model, role="pro")

    assert result.error is None, result
    assert len(embedder.calls) == 1
    assert result.cost_status == "billed"


async def test_an_embedding_item_below_the_models_role_never_reaches_upstream():
    app, services, _upstream, embedder = _setup(embed_role="admin")

    result = await _embed(services, app, role="internal")

    await _assert_refused_before_upstream(result, services, embedder)


async def test_a_visibility_override_closes_an_embedding_model_for_the_batch():
    visibility = _Visibility("admin")
    app, services, _upstream, embedder = _setup(embed_role="free", visibility_resolver=visibility)

    result = await _embed(services, app, model=EMBED_ALIAS, role="internal")

    await _assert_refused_before_upstream(result, services, embedder)
    # The override is keyed by the canonical id, whichever name the item used.
    assert visibility.asked == [EMBED]


async def test_a_visibility_override_opens_an_embedding_model_for_the_batch():
    # The resolver the batch path passes is the application's own: without it
    # the pro baseline would refuse this free owner.
    visibility = _Visibility("free")
    app, services, _upstream, embedder = _setup(embed_role="pro", visibility_resolver=visibility)

    result = await _embed(services, app, role="free")

    assert result.error is None, result
    assert len(embedder.calls) == 1


@pytest.mark.parametrize("model", [EMBED, EMBED_ALIAS])
async def test_an_owner_denylisted_embedding_model_never_reaches_upstream(model):
    # The denylist holds canonical ids; an alias is held to its model's entry.
    app, services, _upstream, embedder = _setup(embed_role="free")

    result = await _embed(services, app, model=model, disabled_models=[EMBED])

    await _assert_refused_before_upstream(result, services, embedder)


async def test_an_embedding_adapter_without_an_access_gate_is_refused():
    app, services, _upstream, embedder = _setup(embed_role=None)
    assert services.router.embedding_routes == {}

    result = await _embed(services, app)

    await _assert_refused_before_upstream(result, services, embedder)


@pytest.mark.parametrize("model", [EMBED, EMBED_ALIAS])
async def test_admission_admits_an_allowed_embedding_model_under_its_canonical_id(model):
    _app, services, _upstream, _embedder = _setup(embed_role="pro")

    assert await _admit_embedding(services, model=model, role="pro") == (EMBED, None)


@pytest.mark.parametrize(
    ("embed_role", "visibility", "owner"),
    [
        pytest.param("admin", None, {"role": "internal"}, id="role"),
        pytest.param("free", _Visibility("admin"), {"role": "internal"}, id="visibility"),
        pytest.param("free", None, {"disabled_models": [EMBED]}, id="denylist"),
        pytest.param(None, None, {}, id="missing-gate"),
    ],
)
async def test_admission_refuses_an_embedding_model_the_owner_may_not_use(
    embed_role, visibility, owner
):
    # Refused at upload exactly like an unknown model, as chat items are, so a
    # batch neither queues work that cannot run nor reveals the model exists.
    _app, services, _upstream, _embedder = _setup(
        embed_role=embed_role, visibility_resolver=visibility
    )

    canonical, problem = await _admit_embedding(services, model=EMBED_ALIAS, **owner)

    assert canonical is None
    assert (problem.code, problem.status, problem.param) == ("model_not_found", 404, "model")
    unknown_canonical, unknown = await _admit_embedding(services, model="no-such-embedding")
    assert unknown is not None and unknown_canonical is None
    assert problem.message == unknown.message.replace("no-such-embedding", EMBED_ALIAS)


async def test_a_messages_item_never_reaches_an_adapter_that_would_drop_a_parameter():
    app, services, upstream, _embedder = _setup()
    body = {**_BODIES["messages"], "thinking": {"type": "enabled", "budget_tokens": 1024}}

    result = await dispatch_item(
        app=app, services=services, user_ctx=_owner(), body=body, batch_id="b", target="messages"
    )

    assert upstream.calls == []
    assert (result.status_code, result.retryable) == (400, False)
    assert result.cost_status == "not_billed"
    assert await _increments(services) == []


async def test_a_success_its_billing_point_could_not_price_is_unknown(monkeypatch):
    app, services, upstream, _embedder = _setup()
    upstream.config.pricing = PRICING
    from serving.servers.routers import completions_cost

    original = completions_cost.CostTracker.charge

    def unpriced(self, **kwargs):
        from serving.batch.attempts import observe_billing

        observe_billing(cost_usd=None)
        return kwargs["routing"]

    monkeypatch.setattr(completions_cost.CostTracker, "charge", unpriced)
    try:
        result = await dispatch_item(
            app=app,
            services=services,
            user_ctx=_owner(),
            body=_BODIES["chat"],
            batch_id="b",
            target="chat",
        )
    finally:
        monkeypatch.setattr(completions_cost.CostTracker, "charge", original)
    assert result.error is None
    assert (result.cost_status, result.cost_usd) == ("unknown", None)


@pytest.mark.parametrize("target", sorted(dispatch._EXECUTORS))
async def test_a_target_runs_without_a_request_or_a_handler(monkeypatch, target):
    """No synthetic HTTP request and no route handler on the batch execution path."""
    from starlette import requests

    from serving.servers.routers import (
        anthropic_messages,
        compat,
        completions,
        embeddings,
        responses,
    )

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a batch item built a Request or called a route handler")

    monkeypatch.setattr(requests.Request, "__init__", refuse)
    for module, handler in (
        (completions, "chat_completions"),
        (compat, "text_completions"),
        (embeddings, "create_embeddings"),
        (anthropic_messages, "anthropic_messages"),
        (responses, "create_response"),
    ):
        monkeypatch.setattr(module, handler, refuse)
    app, services, upstream, embedder = _setup()

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="b",
        target=target,
        protocol_profile="2023-06-01" if target == "messages" else None,
    )

    assert result.error is None, result
    assert result.cost_status == "billed"
    assert len(embedder.calls if target == "embeddings" else upstream.calls) == 1


# -- CNY accounting: the observer sees USD, the ledger sees native ----------------
#
# These tests bind a synthetic CNY policy at a deliberately non-1 rate and run
# the real dispatch path -- the shared protocol executions every online route
# also calls -- for every target. They pin the contract a native ledger
# establishes: the quota ledger is charged once in the configured currency,
# while the batch attempt's ``cost_usd`` is the true USD equivalent of exactly
# that charge. The USD tests above stay untouched and run under the USD default.


@pytest.fixture
def cny_policy():
    """Bind a synthetic CNY policy for one test and restore the previous one.

    ``bind_accounting_policy`` is the production binding function, so this uses
    the same immutable-policy path the gateway uses at startup rather than
    poking module state. Restoration is asserted in the teardown.
    """
    previous = accounting.get_accounting_policy()
    policy = AccountingPolicy(
        currency="CNY",
        usd_to_currency_rate=CNY_RATE,
        rate_date="2026-10-24",
        rate_source="https://example.test/synthetic-rate",
    )
    accounting.bind_accounting_policy(policy)
    try:
        yield policy
    finally:
        accounting.bind_accounting_policy(previous)
        # Fail loudly if the process-wide binding was not restored: a leaked
        # CNY policy would silently change every later USD test.
        assert accounting.get_accounting_policy() == previous


#: The modules that hold each target's billing point. Responses delegates to
#: the chat ``CostTracker``, so its charge is observed through completions_cost.
_BILLING_MODULES = (
    "serving.servers.routers.completions_cost",
    "serving.servers.routers.embeddings",
    "serving.surfaces.messages.settlement",
)


@pytest.fixture
def observed_charges(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record every value a billing point hands to the batch attempt observer.

    ``observe_billing`` is imported into each billing module by name, so the
    recorder is installed on every loaded module that holds the real function.
    The real observer still runs, so dispatch's own ``cost_usd``/status
    bookkeeping is unaffected.
    """
    import importlib

    from serving.batch import attempts as batch_attempts

    # Import every execution module before scanning, so none keeps an
    # unrecorded reference that would make its charge invisible.
    for name in (
        *_BILLING_MODULES,
        "serving.servers.routers.completions",
        "serving.servers.routers.responses",
    ):
        importlib.import_module(name)

    seen: list[Any] = []
    real = batch_attempts.observe_billing

    def recording(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["cost_usd"] if "cost_usd" in kwargs else args[0])
        return real(*args, **kwargs)

    for module in list(sys.modules.values()):
        if module is None or module is batch_attempts:
            continue
        if getattr(module, "observe_billing", None) is real:
            monkeypatch.setattr(module, "observe_billing", recording)
    # Every billing point must be among them; a rename there is a real
    # regression, not a silent skip.
    for name in _BILLING_MODULES:
        assert sys.modules[name].observe_billing is recording, name
    return seen


async def _native_increments(services: AppServices) -> list[Any]:
    """Settle background billing, then return the native ledger charges."""
    store = services.operational_store
    for _ in range(50):
        if store.increment_user_costs.await_count:
            break
        await asyncio.sleep(0.001)
    # Give a hypothetical second increment time to land before asserting.
    for _ in range(20):
        await asyncio.sleep(0.001)
    charges = [cost.cost_amount for cost in written_costs(store)]
    # The spend ledger writes each charge as the exact amount the native
    # counters store (twelve places), never a binary float.
    assert all(isinstance(charge, Decimal) for charge in charges), charges
    assert all(charge == charge.quantize(Decimal("1e-12")) for charge in charges), charges
    return [float(charge) for charge in charges]


def _set_pricing(
    *, upstream: _Upstream, embedder: _Embedder, pricing: dict[str, str] | None
) -> None:
    """Set the price on both adapters' configs, as a models.yaml edit would."""
    upstream.config.pricing = pricing
    embedder.config.pricing = pricing


@pytest.mark.parametrize("target", TARGETS)
async def test_cny_dispatch_charges_native_once_and_reports_the_usd_equivalent(
    target, cny_policy, observed_charges
):
    app, services, upstream, embedder = _setup()
    expected_usd = EMBED_COST if target == "embeddings" else CHAT_COST

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="batch-cny",
        target=target,
        item_id=11,
        attempt=1,
        protocol_profile="2023-06-01" if target == "messages" else None,
    )

    assert result.error is None, result
    assert len(embedder.calls if target == "embeddings" else upstream.calls) == 1
    native = await _native_increments(services)
    assert len(native) == 1, f"{target} was charged natively {len(native)} times"
    # The charged amount is the USD price converted at the configured rate;
    # it is not the USD amount itself.
    assert native[0] == pytest.approx(expected_usd * float(CNY_RATE))
    assert native[0] != pytest.approx(expected_usd)
    # The billing point handed the observer the USD equivalent of exactly the
    # native charge above -- once, not the native amount, not a re-priced value.
    assert observed_charges == [pytest.approx(expected_usd)]
    assert result.cost_status == "billed"
    assert result.cost_usd == pytest.approx(float(native[0]) / float(CNY_RATE))
    assert result.cost_usd == pytest.approx(expected_usd)

    row = await _logged(services)
    # The api_logs pricing snapshot stays in the ledger currency (native CNY),
    # while the batch attempt's ``cost_usd`` above is the USD compatibility value.
    if row.get("pricing") and "prompt" in row["pricing"]:
        assert Decimal(row["pricing"]["prompt"]) == Decimal("1.00") * CNY_RATE
    assert row["metadata"]["batch_job_id"] == "batch-cny"
    assert (row["metadata"]["batch_item_id"], row["metadata"]["batch_attempt"]) == (11, 1)
    assert result.request_id == row["request_id"]


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize(
    ("pricing", "charge", "cost"),
    [
        # A resolvable price of zero is a known zero, never the unknown marker.
        pytest.param(ZERO_PRICING, 0.0, ("billed", 0.0), id="zero-price-is-a-known-zero"),
        # Unknown pricing is reported as unknown, not coerced to a zero charge.
        pytest.param(None, None, ("unknown", None), id="unknown-pricing-is-reported-unknown"),
    ],
)
async def test_cny_zero_or_unknown_pricing_never_charges(
    target, pricing, charge, cost, cny_policy, observed_charges
):
    app, services, upstream, embedder = _setup()
    _set_pricing(upstream=upstream, embedder=embedder, pricing=pricing)

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="batch-cny-free",
        target=target,
        protocol_profile="2023-06-01" if target == "messages" else None,
    )

    assert result.error is None, result
    assert await _native_increments(services) == []
    services.operational_store.increment_user_costs.assert_not_awaited()
    assert observed_charges == [charge]
    assert (result.cost_status, result.cost_usd) == cost


async def test_cny_message_error_answer_is_not_billed(monkeypatch, cny_policy, observed_charges):
    from serving.surfaces.messages import execution as messages_execution

    app, services, _upstream, _embedder = _setup()
    monkeypatch.setattr(
        messages_execution,
        "execute_messages",
        AsyncMock(
            return_value=messages_execution.MessagesError(
                status=529, message="busy", error_type="overloaded_error"
            )
        ),
    )
    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=_BODIES["messages"],
        batch_id="batch-cny-error",
        target="messages",
    )

    assert (result.status_code, result.retryable) == (529, True)
    assert result.cost_status == "not_billed"
    assert await _native_increments(services) == []
    services.operational_store.increment_user_costs.assert_not_awaited()
    # Error answers are never billed: the billing point is never reached.
    assert observed_charges == []


async def test_cny_batch_owner_context_carries_native_quota_through_dispatch(
    cny_policy, observed_charges
):
    """A worker context with native Decimal quota amounts runs unchanged.

    ``authenticate_stored_key`` adds the native ``quota_daily_cost`` /
    ``spent_today`` amounts on a CNY deployment; the shared execution receives
    the context as a read-only snapshot and must bill natively regardless.
    """
    app, services, _upstream, _embedder = _setup()
    owner = {
        **_owner(),
        "quota_daily_cost_usd": float(Decimal("72.5") / CNY_RATE),
        "spent_today_usd": 0.0,
        "quota_daily_cost": Decimal("72.5"),
        "spent_today": Decimal("0"),
    }

    result = await dispatch_item(
        app=app,
        services=services,
        user_ctx=owner,
        body=_BODIES["chat"],
        batch_id="b",
        target="chat",
    )

    assert result.error is None, result
    assert await _native_increments(services) == [pytest.approx(CHAT_COST * float(CNY_RATE))]
    assert result.cost_usd == pytest.approx(CHAT_COST)


_ONLINE_PATHS = {
    "chat": "/v1/chat/completions",
    "embeddings": "/v1/embeddings",
    "messages": "/v1/messages",
    "responses": "/v1/responses",
}


@pytest.mark.parametrize("target", TARGETS)
async def test_cny_online_route_and_batch_item_charge_the_same_native_amount(
    target, cny_policy, observed_charges
):
    """One shared execution: the online route and a batch item bill identically.

    The same body is served once through its HTTP route and once as a batch
    item on fresh services. Both must charge the native ledger once with the
    same amount and report the same USD equivalent to the observer (which only
    the batch attempt listens to).
    """
    from httpx import ASGITransport, AsyncClient

    from serving.servers.auth import verify_api_key
    from serving.servers.middleware.error import install_error_handlers
    from serving.servers.routers import anthropic_messages, completions, embeddings, responses

    app, services, _upstream, _embedder = _setup()
    install_error_handlers(app)
    for module in (completions, embeddings, anthropic_messages, responses):
        app.include_router(module.router)
    app.dependency_overrides[verify_api_key] = _owner
    headers = {"anthropic-version": "2023-06-01"} if target == "messages" else {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(_ONLINE_PATHS[target], json=_BODIES[target], headers=headers)
    assert response.status_code == 200, response.text
    online = await _native_increments(services)

    batch_app, batch_services, _u, _e = _setup()
    result = await dispatch_item(
        app=batch_app,
        services=batch_services,
        user_ctx=_owner(),
        body=_BODIES[target],
        batch_id="batch-parity",
        target=target,
        protocol_profile="2023-06-01" if target == "messages" else None,
    )
    assert result.error is None, result
    batch = await _native_increments(batch_services)

    expected_usd = EMBED_COST if target == "embeddings" else CHAT_COST
    assert online == batch == [pytest.approx(expected_usd * float(CNY_RATE))]
    # The online billing point reports too (nothing listens outside a batch);
    # both reports are the USD equivalent of the identical native charge.
    assert observed_charges == [pytest.approx(expected_usd)] * 2
    assert result.cost_usd == pytest.approx(expected_usd)
