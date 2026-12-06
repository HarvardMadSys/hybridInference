"""The context a shadow runs in and the caller it runs as: seeded for it, never the user's."""

from __future__ import annotations

import asyncio
import time

import pytest

from routing import prefill_load
from serving.adapters.upstream_limiter import UpstreamConcurrencyLimiter, UpstreamQueueWaitExpired
from serving.experiments.context import (
    ExperimentFork,
    is_shadow_request_id,
    namespaced,
    new_shadow_request_id,
    shadow_caller,
    shadow_context,
    shadow_priority,
)
from serving.spend_ledger import SPEND_CHECK_KEY
from serving.utils import context as req_ctx
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.experiments import NOW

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
    req_ctx.EXPERIMENT_FORK: ExperimentFork("e1", 1, "shd_abc"),
}


def _ip(address: str = "203.0.113.7", *, resolved: bool = True) -> ClientIpInfo:
    return ClientIpInfo(
        client_ip=address if resolved else "unknown",
        peer_ip=address,
        source="peer",
        trusted_proxy_headers=False,
        resolved=resolved,
    )


def _seed(**changes):
    values = {
        "experiment_id": "e1",
        "shadow_request_id": "shd_abc",
        "role": "pro",
        "priority": 0,
        "primary_context": _USER_SCOPE,
    }
    values.update(changes)
    return shadow_context(**values)


def _read(context) -> dict:
    return context.run(req_ctx.get)


def test_the_shadow_gets_its_own_identity_and_none_of_the_users_holds():
    seeded = _read(_seed())
    assert seeded["request_id"] == "shd_abc"
    assert seeded[req_ctx.USER_ROLE] == "pro"
    assert seeded[req_ctx.UPSTREAM_PRIORITY] == 0
    assert seeded[req_ctx.UPSTREAM_NO_WAIT] is True
    assert seeded[req_ctx.SHADOW_RUN] == "e1"
    assert seeded[req_ctx.PRICING_TIME] == NOW
    assert seeded[req_ctx.PRICING_SNAPSHOT] == "snapshot"
    assert seeded[req_ctx.REQUEST_RECEIVED] == 123.0
    for absent in (
        "user_id",
        "auth_key_hash",
        "affinity_key",
        req_ctx.PROJECT_ID,
        req_ctx.SPEND_RESERVATION,
        req_ctx.UPSTREAM_ENGINE_HOLD,
        req_ctx.UPSTREAM_DISPATCH_WATCH,
        req_ctx.UPSTREAM_DISPATCH_RECORD,
        req_ctx.UPSTREAM_ADMISSION,
        # The shadow is no sample of its own: its rows are never tagged.
        req_ctx.EXPERIMENT_FORK,
    ):
        assert absent not in seeded


async def test_a_shadow_never_waits_for_an_upstream_slot_whatever_deadline_a_router_pushes():
    """A Fixed router pushes its own queue deadline, None without an offload route.

    The shadow must still leave at once rather than queue for the key's next
    slot ahead of users' requests that come after it.
    """
    limiter = UpstreamConcurrencyLimiter(initial_limit=1, max_limit=1, acquire_timeout=5.0)
    users_request = await limiter.acquire("zai", "sk-shared", base_url="https://api.z.ai/v4")

    async def attempt_under_a_fixed_router():
        with req_ctx.push(**{req_ctx.UPSTREAM_QUEUE_DEADLINE: None}):
            return await limiter.acquire("zai", "sk-shared", base_url="https://api.z.ai/v4")

    started = time.monotonic()
    shadow = asyncio.get_running_loop().create_task(attempt_under_a_fixed_router(), context=_seed())
    with pytest.raises(UpstreamQueueWaitExpired):
        await shadow

    assert time.monotonic() - started < 1.0
    assert all(state["waiting"] == 0 for state in limiter.snapshot().values())
    users_request.release(status_code=200)
    # With a slot free, a shadow takes it.
    shadow = asyncio.get_running_loop().create_task(attempt_under_a_fixed_router(), context=_seed())
    slot = await shadow
    slot.release(status_code=200)


def test_a_shadow_of_an_unknown_role_is_the_least_privileged_never_unrestricted():
    assert _read(_seed(role=None))[req_ctx.USER_ROLE] == "free"
    assert _read(_seed(role=""))[req_ctx.USER_ROLE] == "free"


def test_pricing_and_arrival_are_only_carried_when_the_user_had_them():
    seeded = _read(_seed(primary_context={}))
    assert req_ctx.PRICING_TIME not in seeded
    assert req_ctx.PRICING_SNAPSHOT not in seeded
    assert req_ctx.REQUEST_RECEIVED not in seeded
    # A flag is no arrival time.
    assert req_ctx.REQUEST_RECEIVED not in _read(
        _seed(primary_context={req_ctx.REQUEST_RECEIVED: True})
    )


async def test_seeding_never_touches_the_users_context():
    token = req_ctx._ctx.set(dict(_USER_SCOPE))
    try:
        seeded = _seed()

        async def shadow() -> str:
            req_ctx.update({"model": "chat-b", "provider": "candidate"})
            return req_ctx.get()["request_id"]

        assert await asyncio.create_task(shadow(), context=seeded) == "shd_abc"
        assert req_ctx.get() == _USER_SCOPE
        assert _read(seeded)["model"] == "chat-b"
    finally:
        req_ctx._ctx.reset(token)


def _user(**changes) -> dict:
    user = {
        "user_id": "u-1",
        "user_name": "Ada",
        "role": "pro",
        "authenticated": True,
        "auth_key_hash": "hash-of-users-key",
        "agent_grant_id": None,
        SPEND_CHECK_KEY: object(),
    }
    user.update(changes)
    return user


def test_the_shadow_runs_as_the_user_without_their_spend_check_key_or_name():
    user = _user()
    caller = shadow_caller(user, experiment_id="e1", client_ip=_ip())
    # The user's id and role stay, so access checks and history read alike.
    assert (caller["user_id"], caller["role"], caller["authenticated"]) == ("u-1", "pro", True)
    assert SPEND_CHECK_KEY not in caller
    assert caller["auth_key_hash"] == namespaced("e1", "hash-of-users-key")
    assert "hash-of-users-key" not in caller["auth_key_hash"]
    # Alerts that name the callers of a failure name the experiment.
    assert caller["user_name"] == "experiment e1"
    # The user's own caller is left as it was.
    assert user["auth_key_hash"] == "hash-of-users-key"
    assert SPEND_CHECK_KEY in user


def test_the_shadows_key_follows_the_users_affinity_into_the_experiments_namespace():
    # A grant has no key hash: its affinity is its grant id, namespaced.
    grant = shadow_caller(
        _user(auth_key_hash=None, agent_grant_id="g-1"), experiment_id="e1", client_ip=_ip()
    )
    assert grant["auth_key_hash"] == namespaced("e1", "grant:g-1")
    # An anonymous caller keys on their address, namespaced.
    anonymous = shadow_caller(_user(auth_key_hash=None), experiment_id="e1", client_ip=_ip())
    assert anonymous["auth_key_hash"] == namespaced("e1", "ip:203.0.113.7")
    # With no key and no resolved address, the user's request was non-sticky;
    # so is the shadow.
    unresolved = shadow_caller(
        _user(auth_key_hash=None), experiment_id="e1", client_ip=_ip(resolved=False)
    )
    assert unresolved["auth_key_hash"] is None


def test_namespacing_is_stable_per_experiment_and_value():
    assert namespaced("e1", "a") == namespaced("e1", "a")
    assert namespaced("e1", "a") != namespaced("e1", "b")
    assert namespaced("e1", "a") != namespaced("e2", "a")
    assert namespaced("e1", "a").startswith("shd:e1:")
    assert namespaced("e1", None) is None
    assert namespaced("e1", "") is None


def test_shadow_ids_and_the_samples_mark():
    first, second = new_shadow_request_id(), new_shadow_request_id()
    assert first != second
    assert is_shadow_request_id(first)
    assert len(first) == len("shd_") + 24
    assert not is_shadow_request_id("req_abc")
    assert not is_shadow_request_id(None)
    assert ExperimentFork("e1", 3, first).log_tag() == {
        "id": "e1",
        "version": 3,
        "shadow_request_id": first,
    }


def test_lowest_priority_is_the_elephant_tier_read_when_called(monkeypatch):
    assert shadow_priority("lowest", 10) == prefill_load.PRIORITY_ELEPHANT
    monkeypatch.setattr(prefill_load, "PRIORITY_ELEPHANT", -5)
    assert shadow_priority("lowest", 10) == -5


def test_faithful_priority_is_the_users_tier(monkeypatch):
    assert shadow_priority("faithful", 10) == prefill_load.priority_for_prefill(10)
    monkeypatch.setattr(prefill_load, "priority_for_prefill", lambda tokens: tokens * 2)
    assert shadow_priority("faithful", 7) == 14
