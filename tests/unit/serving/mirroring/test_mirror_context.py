"""The context a copy runs in: seeded for the copy, and never the user's."""

from __future__ import annotations

import asyncio
import time

import pytest

from routing import prefill_load
from serving.adapters.upstream_limiter import UpstreamConcurrencyLimiter, UpstreamQueueWaitExpired
from serving.mirroring.context import (
    copy_priority,
    is_mirror_request_id,
    mirror_context,
    mirror_user_id,
    namespaced,
    new_mirror_request_id,
)
from serving.utils import context as req_ctx
from tests.fixtures.traffic_mirror import NOW

_USER_SCOPE = {
    "request_id": "req_user",
    "user_id": "u-1",
    "user_name": "Ada",
    "auth_key_hash": "hash-of-users-key",
    "affinity_key": "hash-of-users-key",
    req_ctx.USER_ROLE: "pro",
    req_ctx.PROJECT_ID: "p-1",
    req_ctx.SPEND_RESERVATION: object(),
    req_ctx.PRICING_TIME: NOW,
    req_ctx.PRICING_SNAPSHOT: "snapshot",
    req_ctx.REQUEST_RECEIVED: 123.0,
    req_ctx.UPSTREAM_ENGINE_HOLD: object(),
    req_ctx.UPSTREAM_DISPATCH_WATCH: object(),
    req_ctx.UPSTREAM_DISPATCH_RECORD: object(),
}


def _seed(**changes):
    values = {
        "test_id": "t1",
        "mirror_request_id": "mir_abc",
        "role": "pro",
        "affinity_key": "hash-of-users-key",
        "priority": 0,
        "primary_context": _USER_SCOPE,
    }
    values.update(changes)
    return mirror_context(**values)


def _read(context) -> dict:
    return context.run(req_ctx.get)


def test_the_copy_gets_its_own_identity_and_none_of_the_users_holds():
    seeded = _read(_seed())
    assert seeded["request_id"] == "mir_abc"
    assert seeded["user_id"] == "traffic_mirror:t1"
    assert seeded["affinity_key"].startswith("mirror:t1:")
    assert "hash-of-users-key" not in seeded["affinity_key"]
    assert seeded[req_ctx.USER_ROLE] == "pro"
    assert seeded[req_ctx.UPSTREAM_PRIORITY] == 0
    assert seeded[req_ctx.UPSTREAM_NO_WAIT] is True
    assert seeded[req_ctx.PRICING_TIME] == NOW
    assert seeded[req_ctx.PRICING_SNAPSHOT] == "snapshot"
    assert seeded[req_ctx.REQUEST_RECEIVED] == 123.0
    for absent in (
        "auth_key_hash",
        req_ctx.PROJECT_ID,
        req_ctx.SPEND_RESERVATION,
        req_ctx.UPSTREAM_ENGINE_HOLD,
        req_ctx.UPSTREAM_DISPATCH_WATCH,
        req_ctx.UPSTREAM_DISPATCH_RECORD,
        req_ctx.UPSTREAM_ADMISSION,
    ):
        assert absent not in seeded


async def test_a_copy_never_waits_for_an_upstream_slot_whatever_deadline_a_router_pushes():
    """A Fixed router pushes its own queue deadline, None without an offload route.

    The copy must still leave at once rather than queue for the key's next slot
    ahead of users' requests that come after it.
    """
    limiter = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=5.0)
    users_request = await limiter.acquire("zai", "sk-shared", base_url="https://api.z.ai/v4")

    async def attempt_under_a_fixed_router():
        with req_ctx.push(**{req_ctx.UPSTREAM_QUEUE_DEADLINE: None}):
            return await limiter.acquire("zai", "sk-shared", base_url="https://api.z.ai/v4")

    started = time.monotonic()
    copy = asyncio.get_running_loop().create_task(attempt_under_a_fixed_router(), context=_seed())
    with pytest.raises(UpstreamQueueWaitExpired):
        await copy

    assert time.monotonic() - started < 1.0
    assert all(state["waiting"] == 0 for state in limiter.snapshot().values())
    users_request.release(status_code=200)
    # With a slot free, a copy takes it.
    copy = asyncio.get_running_loop().create_task(attempt_under_a_fixed_router(), context=_seed())
    slot = await copy
    slot.release(status_code=200)


def test_a_copy_of_an_unknown_role_is_the_least_privileged_never_unrestricted():
    assert _read(_seed(role=None))[req_ctx.USER_ROLE] == "free"
    assert _read(_seed(role=""))[req_ctx.USER_ROLE] == "free"


def test_a_non_sticky_request_makes_a_non_sticky_copy():
    seeded = _read(_seed(affinity_key=None))
    # Present and None: the key pool reads that as "pick any key", not "_anon".
    assert "affinity_key" in seeded
    assert seeded["affinity_key"] is None


def test_pricing_is_only_carried_when_the_user_had_it():
    seeded = _read(_seed(primary_context={}))
    assert req_ctx.PRICING_TIME not in seeded
    assert req_ctx.PRICING_SNAPSHOT not in seeded
    assert req_ctx.REQUEST_RECEIVED not in seeded


async def test_seeding_never_touches_the_users_context():
    token = req_ctx._ctx.set(dict(_USER_SCOPE))
    try:
        seeded = _seed()

        async def copy() -> str:
            req_ctx.update({"model": "chat-b", "provider": "candidate"})
            return req_ctx.get()["request_id"]

        assert await asyncio.create_task(copy(), context=seeded) == "mir_abc"
        assert req_ctx.get() == _USER_SCOPE
        assert _read(seeded)["model"] == "chat-b"
    finally:
        req_ctx._ctx.reset(token)


def test_namespacing_is_stable_per_test_and_value():
    assert namespaced("t1", "a") == namespaced("t1", "a")
    assert namespaced("t1", "a") != namespaced("t1", "b")
    assert namespaced("t1", "a") != namespaced("t2", "a")
    assert namespaced("t1", None) is None
    assert namespaced("t1", "") is None


def test_mirror_ids():
    first, second = new_mirror_request_id(), new_mirror_request_id()
    assert first != second
    assert is_mirror_request_id(first)
    assert len(first) == len("mir_") + 24
    assert not is_mirror_request_id("req_abc")
    assert not is_mirror_request_id(None)
    assert mirror_user_id("t1") == "traffic_mirror:t1"


def test_lowest_priority_is_the_elephant_tier_read_when_called(monkeypatch):
    assert copy_priority("lowest", 10) == prefill_load.PRIORITY_ELEPHANT
    monkeypatch.setattr(prefill_load, "PRIORITY_ELEPHANT", -5)
    assert copy_priority("lowest", 10) == -5


def test_faithful_priority_is_the_users_tier(monkeypatch):
    assert copy_priority("faithful", 10) == prefill_load.priority_for_prefill(10)
    monkeypatch.setattr(prefill_load, "priority_for_prefill", lambda tokens: tokens * 2)
    assert copy_priority("faithful", 7) == 14
