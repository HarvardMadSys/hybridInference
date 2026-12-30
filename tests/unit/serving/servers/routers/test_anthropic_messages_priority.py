"""Prefill accounting and scheduling priority on the Anthropic Messages surface.

/v1/messages picks its own adapter and never enters FixedRouter, so none of the
router's prefill accounting applied here -- and this is where the
prefill-dominated Claude Code traffic arrives. A local sglang backend started
with --enable-priority-scheduling would therefore have ordered its queue by
arrival for exactly the requests the priority exists to order.

Companion to test_anthropic_messages_health_recording.py, which covers the other
half of what this surface has to do for itself.
"""

from __future__ import annotations

import asyncio

import pytest

from routing.endpoints import endpoint_id_for_adapter
from routing.prefill_load import PRIORITY_ELEPHANT, PRIORITY_INTERACTIVE

# The OpenAI-compatible route on this fixture, reached through the Anthropic
# surface's translation -- the shape a local sglang backend has here.
COMPAT_MODEL = "glm-4.7"


def _auth():
    from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

    return {"x-api-key": ANTHROPIC_TEST_API_KEY}


def _body(**overrides):
    body = {
        "model": COMPAT_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    body.update(overrides)
    return body


def _adapter(router):
    adapter, _weight = router.routes[COMPAT_MODEL].adapters[0]
    return adapter


@pytest.fixture
def no_log_store(monkeypatch):
    captured: dict = {}
    from serving.surfaces.messages import settlement as messages_settlement

    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kwargs: captured.update(kwargs)
    )
    return captured


@pytest.fixture
def priority_route(anthropic_compat_router):
    """Mark the dispatch route as an sglang server running priority scheduling."""
    adapter = _adapter(anthropic_compat_router)
    original = adapter.config.priority_scheduling
    adapter.config.priority_scheduling = True
    yield adapter
    adapter.config.priority_scheduling = original


def _capture_upstream(monkeypatch):
    """Record the body the OpenAI-compatible adapter sends upstream.

    The Anthropic body is translated to OpenAI form by ``BaseAdapter.messages``
    before it reaches this payload, which is exactly the path a local sglang
    backend serves Claude Code traffic through.
    """
    sent: dict = {}
    upstream_resp = {
        "id": "chatcmpl-ok",
        "object": "chat.completion",
        "model": "glm-4.7",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "Hi"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
    }

    async def fake_post(self, url, payload):
        sent.clear()
        sent.update(payload or {})
        return upstream_resp

    from serving.adapters.openai_compat import OpenAICompatAdapter

    monkeypatch.setattr(OpenAICompatAdapter, "_post_with_pool", fake_post)
    return sent


@pytest.mark.asyncio
async def test_route_without_the_flag_is_not_stamped(
    anthropic_test_client, anthropic_compat_router, monkeypatch, no_log_store
):
    # The flag says the *server* understands the field. A remote Anthropic
    # endpoint that validates its request body must not receive it.
    sent = _capture_upstream(monkeypatch)

    r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())

    assert r.status_code == 200
    assert "priority" not in sent
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_lease_is_returned_after_a_successful_request(
    anthropic_test_client, anthropic_compat_router, monkeypatch, no_log_store, priority_route
):
    """A leaked lease would leave the endpoint permanently charged for prefill.

    That is worse than no accounting at all: selection would steer traffic away
    from a replica that is actually idle, forever.
    """
    _capture_upstream(monkeypatch)
    endpoint_id = endpoint_id_for_adapter(_adapter(anthropic_compat_router))

    r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())

    assert r.status_code == 200
    assert anthropic_compat_router.prefill_load.backlog(endpoint_id) == 0
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_lease_is_returned_after_a_failed_request(
    anthropic_test_client, anthropic_compat_router, monkeypatch, no_log_store, priority_route
):
    # Every except arm on this handler returns its own error response, so the
    # release has to come from a finally that covers all of them.
    from serving.adapters.key_pool import KeyPoolExhausted

    async def fake_post(self, url, payload):
        raise KeyPoolExhausted("all keys muted")

    from serving.adapters.openai_compat import OpenAICompatAdapter

    monkeypatch.setattr(OpenAICompatAdapter, "_post_with_pool", fake_post)
    endpoint_id = endpoint_id_for_adapter(_adapter(anthropic_compat_router))

    r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())

    assert r.status_code == 429
    assert anthropic_compat_router.prefill_load.backlog(endpoint_id) == 0
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_cache_control_blocks_do_not_break_the_warm_path(
    anthropic_test_client, anthropic_compat_router, monkeypatch, no_log_store, priority_route
):
    """Evidence must describe the prompt that is dispatched, not the one received.

    ``_sanitize_for_openai_backend`` strips Anthropic-only fields from the
    message dicts in place before an OpenAI-backed dispatch. Sizing and
    anchoring the pre-sanitized form stored evidence for a prompt that was never
    sent, and the next turn -- re-walking the same mutated dicts -- failed its
    own containment check every time, so a long session was re-priced from its
    full size on every turn. cache_control is exactly what Claude Code sends, so
    this broke the warm path for the traffic the feature exists to serve.
    """
    sent = _capture_upstream(monkeypatch)
    system = [
        {
            "type": "text",
            "text": "You are a coding agent. " * 40_000,
            "cache_control": {"type": "ephemeral"},
        }
    ]
    opening = [{"role": "user", "content": [{"type": "text", "text": "find the bug"}]}]

    r1 = await anthropic_test_client.post(
        "/v1/messages", json=_body(system=system, messages=opening), headers=_auth()
    )
    assert r1.status_code == 200
    assert sent["priority"] == PRIORITY_ELEPHANT

    follow_up = [
        *opening,
        {"role": "assistant", "content": [{"type": "text", "text": "looking"}]},
        {"role": "user", "content": [{"type": "text", "text": "and now?"}]},
    ]
    r2 = await anthropic_test_client.post(
        "/v1/messages", json=_body(system=system, messages=follow_up), headers=_auth()
    )

    assert r2.status_code == 200
    assert sent["priority"] == PRIORITY_INTERACTIVE
    await asyncio.sleep(0)


def _forget_spy(monkeypatch, tracker) -> list[str]:
    """Record every endpoint the tracker is told to forget, and still forget it."""
    forgotten: list[str] = []
    real_forget = tracker.forget_endpoint
    monkeypatch.setattr(
        tracker, "forget_endpoint", lambda eid: (forgotten.append(eid), real_forget(eid))[1]
    )
    return forgotten


@pytest.mark.asyncio
async def test_failed_dispatch_forgets_the_endpoint_hints(
    anthropic_test_client, anthropic_compat_router, monkeypatch, no_log_store, priority_route
):
    """This surface records its own outcomes, so it must forget its own hints.

    `FixedRouter._on_failure` drops an endpoint's warm-prefix hints when a
    failure can mean it restarted and lost its radix cache -- a 5xx, or no
    answer at all. Without the same call here, the chat path would forget a
    restarted backend while Claude Code traffic kept discounting against a cache
    that no longer exists -- and a cold continuation stamped interactive is one
    that preempts.
    """
    import aiohttp

    from serving.adapters.openai_compat import OpenAICompatAdapter

    tracker = anthropic_compat_router.prefill_load
    endpoint_id = endpoint_id_for_adapter(_adapter(anthropic_compat_router))
    forgotten = _forget_spy(monkeypatch, tracker)

    async def fake_post(self, url, payload):
        raise aiohttp.ClientResponseError(
            request_info=None, history=None, status=502, message="bad gateway"
        )

    monkeypatch.setattr(OpenAICompatAdapter, "_post_with_pool", fake_post)

    r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())

    assert r.status_code == 502
    assert forgotten == [endpoint_id]
    assert tracker.backlog(endpoint_id) == 0
    await asyncio.sleep(0)


def _client_400():
    import aiohttp

    return aiohttp.ClientResponseError(
        request_info=None, history=None, status=400, message="bad request"
    )


def _all_keys_muted():
    from serving.adapters.key_pool import KeyPoolExhausted

    return KeyPoolExhausted("all keys muted")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_error", "status"),
    [(_client_400, 400), (_all_keys_muted, 429)],
    ids=["upstream-400", "key-pool-exhausted"],
)
async def test_a_failure_that_cannot_lose_the_cache_keeps_the_hints(
    anthropic_test_client,
    anthropic_compat_router,
    monkeypatch,
    no_log_store,
    priority_route,
    make_error,
    status,
):
    """One caller's bad request, or a refusal before anything was sent, is no restart.

    An endpoint that answered a 4xx is up with its cache intact, and one whose
    keys were all muted was never reached. Forgetting on either let any caller
    wipe every other caller's warm-prefix hints for the endpoint.
    """
    from serving.adapters.openai_compat import OpenAICompatAdapter

    tracker = anthropic_compat_router.prefill_load
    endpoint_id = endpoint_id_for_adapter(_adapter(anthropic_compat_router))
    forgotten = _forget_spy(monkeypatch, tracker)

    async def fake_post(self, url, payload):
        raise make_error()

    monkeypatch.setattr(OpenAICompatAdapter, "_post_with_pool", fake_post)

    r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())

    assert r.status_code == status
    assert forgotten == []
    assert tracker.backlog(endpoint_id) == 0
    await asyncio.sleep(0)
