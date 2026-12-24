"""Unit tests for KeyPool — sequential rotation with affinity, then a short mute.

Selection is sequential: the pool hands out the earliest usable key and only
advances to a later key once an earlier one is muted or already tried by this
request. *Any* upstream error (429, other 4xx/5xx, or a non-HTTP failure
signalled by ``status_code=0``) moves the request off the leased key.

Rotation comes first: while the caller still has an untried usable key,
``release`` reports ``ROTATED`` and leaves the failing key selectable. Only
when there is nothing left to rotate to does the key take a ``MUTE_SECONDS``
(20 second) cooldown — except that a key-specific failure (429/401/402/403)
landing on the *sole* usable key gets ``SOLE_KEY_BACKOFF_THRESHOLD`` free
passes first, then backs off from ``SOLE_KEY_BACKOFF_BASE_SECONDS`` up to the
same ``MUTE_SECONDS`` ceiling.

``release`` takes the keys this request has already used as ``tried``. Empty
(the default) means no rotation loop is driving it — a rotation loop always
records the key it is about to use — so those releases go straight to the mute
path. Tests that exercise rotation pass ``tried`` explicitly, exactly as the
adapter's loop does.
"""

from __future__ import annotations

import pytest

from serving.adapters.key_pool import (
    KeyPool,
    KeyPoolEmpty,
    KeyPoolExhausted,
    KeyPoolRoleRestricted,
    ReleaseOutcome,
    should_mute_status,
)

MUTE = KeyPool.MUTE_SECONDS


def test_keypool_constructor_rejects_empty_keys():
    """Constructing with zero keys is a config error."""
    with pytest.raises(ValueError):
        KeyPool(keys=[], provider_label="test")


def test_same_user_keeps_same_key_within_ttl(monkeypatch):
    """Same affinity_key returns the same index for 5 minutes."""
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")

    # Freeze time at t0
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    k1, _ = pool.acquire("user-A")
    fake_now[0] += 60  # +60s
    k2, _ = pool.acquire("user-A")
    fake_now[0] += 200  # +200s — still within 300s
    k3, _ = pool.acquire("user-A")

    assert k1 == k2 == k3


def test_affinity_re_pick_after_ttl_stays_on_first_key(monkeypatch):
    """After the affinity TTL, a fresh pick still lands on the first usable key."""
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")

    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    k_first, _ = pool.acquire("user-A")
    # Advance well past the affinity TTL; k0 was never muted, so it is re-picked.
    fake_now[0] += 301

    k_second, _ = pool.acquire("user-A")
    assert k_first == k_second == "k0"


@pytest.mark.parametrize("status_code", [429, 500, 0])
def test_release_mutes_for_mute_seconds_when_nothing_to_rotate_to(monkeypatch, status_code):
    """Key-specific / transient failures (and the network sentinel 0) mute for 20s.

    No ``tried`` set, so this release has no rotation loop behind it (the
    mid-stream case) and takes the mute path straight away.
    """
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    _, lease = pool.acquire("user-A")
    pool.release(lease, status_code=status_code)

    assert pool._keys[lease.key_index].cooldown_until == pytest.approx(1000.0 + MUTE)


def test_release_request_scoped_4xx_does_not_mute():
    """Request-scoped client errors fail on every key, so they must not mute."""
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    _, lease = pool.acquire("user-A")
    pool.release(lease, status_code=400)
    assert pool._keys[lease.key_index].cooldown_until == 0.0


@pytest.mark.parametrize("status_code", [408, 500, 0])
def test_release_transient_error_does_not_mute_sole_key(status_code):
    """A transient/provider-side error must not take the only usable key offline."""
    pool = KeyPool(keys=["only"], provider_label="test")
    _, lease = pool.acquire("user-A")
    outcome = pool.release(lease, status_code=status_code)
    assert outcome is ReleaseOutcome.PROPAGATE
    assert pool._keys[0].cooldown_until == 0.0


@pytest.mark.parametrize("status_code", [429, 403])
def test_release_key_specific_error_gives_sole_key_free_passes(monkeypatch, status_code):
    """Quota/auth/payment failures get free passes on the sole key before muting.

    There's nowhere to rotate to, so a single blip must not cost a mute at all
    — only a sustained streak past SOLE_KEY_BACKOFF_THRESHOLD starts muting
    (see test_release_key_specific_error_backs_off_sole_key).
    """
    pool = KeyPool(keys=["only"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    _, lease = pool.acquire("user-A")
    for _ in range(pool.SOLE_KEY_BACKOFF_THRESHOLD):
        assert pool.release(lease, status_code=status_code) is ReleaseOutcome.PROPAGATE
        assert pool._keys[0].cooldown_until == 0.0
        _, lease = pool.acquire("user-A")


def test_release_key_specific_error_backs_off_sole_key_exponentially(monkeypatch):
    """Past the free-pass threshold, sole-key mutes grow to the MUTE_SECONDS cap."""
    pool = KeyPool(keys=["only"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    # Burn through the free passes first.
    for _ in range(pool.SOLE_KEY_BACKOFF_THRESHOLD):
        _, lease = pool.acquire("user-A")
        assert pool.release(lease, status_code=429) is ReleaseOutcome.PROPAGATE
        fake_now[0] += 1

    expected_durations = [pool.SOLE_KEY_BACKOFF_BASE_SECONDS * (2**step) for step in range(5)]
    for expected in expected_durations:
        _, lease = pool.acquire("user-A")
        before = fake_now[0]
        assert pool.release(lease, status_code=429) is ReleaseOutcome.MUTED
        assert pool._keys[0].cooldown_until == pytest.approx(before + min(expected, MUTE))
        # Jump past this cooldown so the next iteration can acquire again.
        fake_now[0] = pool._keys[0].cooldown_until + 1

    # Enough consecutive failures have now accrued that the mute is pinned at
    # the full MUTE_SECONDS ceiling, same as the nothing-to-rotate-to case.
    _, lease = pool.acquire("user-A")
    before = fake_now[0]
    assert pool.release(lease, status_code=429) is ReleaseOutcome.MUTED
    assert pool._keys[0].cooldown_until == pytest.approx(before + MUTE)


def test_success_resets_sole_key_backoff_streak(monkeypatch):
    """A 2xx clears the consecutive-failure streak, restoring the free passes."""
    pool = KeyPool(keys=["only"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    _, lease = pool.acquire("user-A")
    pool.release(lease, status_code=429)  # 1st free pass, consecutive_failures=1
    _, lease = pool.acquire("user-A")
    pool.release(lease, status_code=200)  # success — resets the streak
    assert pool._keys[0].consecutive_failures == 0

    _, lease = pool.acquire("user-A")
    outcome = pool.release(lease, status_code=429)  # back to the 1st free pass
    assert outcome is ReleaseOutcome.PROPAGATE
    assert pool._keys[0].cooldown_until == 0.0


def test_release_transient_error_keeps_last_usable_key(monkeypatch):
    """In a multi-key pool, a transient error never mutes the last usable key."""
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    # Mute k0 (key-specific), then a transient 500 hits k1 — the last usable key.
    _, lease0 = pool.acquire("user-A")
    assert pool.release(lease0, status_code=429) is ReleaseOutcome.MUTED
    _, lease1 = pool.acquire("user-B")
    assert lease1.key_index == 1
    outcome = pool.release(lease1, status_code=500)
    assert outcome is ReleaseOutcome.PROPAGATE
    assert pool._keys[1].cooldown_until == 0.0


def test_release_propagates_for_non_muting_statuses():
    """2xx and request-scoped 4xx report PROPAGATE so callers surface the error.

    Passing ``tried`` makes no difference: a request-scoped error fails the same
    way on every key, so it must not rotate even when another key is free.
    """
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    _, lease = pool.acquire("user-A")
    assert pool.release(lease, status_code=200) is ReleaseOutcome.PROPAGATE
    assert pool.release(lease, status_code=400) is ReleaseOutcome.PROPAGATE
    assert pool.release(lease, status_code=400, tried={0}) is ReleaseOutcome.PROPAGATE


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (0, True),
        (200, False),
        (401, True),
        (402, True),
        (403, True),
        (404, False),
        (408, True),
        (409, False),
        (425, True),
        (429, True),
        (499, False),
        (500, True),
        (599, True),
    ],
)
def test_should_mute_status(status_code, expected):
    assert should_mute_status(status_code) is expected


def test_mid_affinity_user_re_picks_when_bound_key_muted(monkeypatch):
    """If the bound key is muted mid-window, the user is reassigned."""
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    k_first, lease = pool.acquire("user-A")
    pool.release(lease, status_code=500)
    # User-A's affinity points at k0, but k0 is muted.
    k_second, _ = pool.acquire("user-A")
    assert k_first == "k0"
    assert k_second == "k1"


def test_mute_recovers_after_backoff_window(monkeypatch):
    pool = KeyPool(keys=["k0"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    # Burn through the free passes, then trigger the first backoff mute.
    for _ in range(pool.SOLE_KEY_BACKOFF_THRESHOLD):
        _, lease = pool.acquire("user-A")
        pool.release(lease, status_code=429)
    _, lease = pool.acquire("user-A")
    pool.release(lease, status_code=429)
    duration = pool._keys[0].cooldown_until - fake_now[0]
    assert duration == pytest.approx(pool.SOLE_KEY_BACKOFF_BASE_SECONDS)

    # Still muted just before the window closes.
    fake_now[0] += duration - 1
    with pytest.raises(KeyPoolExhausted):
        pool.acquire("user-B")

    # Window elapsed — key is usable again.
    fake_now[0] += 2
    k, _ = pool.acquire("user-B")
    assert k == "k0"


def test_affinity_sweep_drops_expired_entries(monkeypatch):
    pool = KeyPool(keys=["k0"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    # Seed affinity dict with 1500 expired-soon entries
    for i in range(1500):
        pool.acquire(f"user-{i}")

    fake_now[0] += 301  # everything expired now
    pool.acquire("trigger-sweep")

    # Sweep happened: expired entries should be gone, only the new one remains
    # plus any whose affinity wasn't expired (none, since we advanced past TTL)
    assert len(pool._affinity) == 1
    assert "trigger-sweep" in pool._affinity


def test_concurrent_acquires_all_use_the_first_key():
    """Many threads acquiring as new users all concentrate on k0, no race."""
    import threading

    NUM_KEYS = 4
    NUM_USERS = 400

    pool = KeyPool(keys=[f"k{i}" for i in range(NUM_KEYS)], provider_label="test")

    results: list[int] = []
    lock = threading.Lock()

    def worker(uid: int) -> None:
        _, lease = pool.acquire(f"user-{uid}")
        with lock:
            results.append(lease.key_index)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(NUM_USERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Every acquire landed on the first key.
    assert len(results) == NUM_USERS
    assert all(idx == 0 for idx in results)


# --- rotate first, mute as a last resort -----------------------------------


def test_mute_seconds_is_twenty():
    """The mute window is 20s: long enough to move traffic, short to recover.

    Pinned because it is the number an operator feels — a muted key is capacity
    the pool is not spending, and every caller-facing ``retry-after`` for an
    exhausted pool is derived from it.
    """
    assert KeyPool.MUTE_SECONDS == 20.0


@pytest.mark.parametrize("status_code", [429, 500, 0])
def test_release_rotates_without_muting_while_a_key_is_untried(monkeypatch, status_code):
    """A failure with somewhere to go rotates; the failing key keeps its place."""
    pool = KeyPool(keys=["k0", "k1", "k2"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    _, lease = pool.acquire("user-A")
    outcome = pool.release(lease, status_code=status_code, tried={lease.key_index})

    assert outcome is ReleaseOutcome.ROTATED
    assert pool._keys[lease.key_index].cooldown_until == 0.0
    # The streak still counts, so a key that keeps failing arrives at the mute
    # path already partway through its backoff.
    assert pool._keys[lease.key_index].consecutive_failures == 1


def test_release_mutes_once_every_key_has_been_tried(monkeypatch):
    """The last key a request reaches has nowhere to rotate to, so it mutes."""
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    _, first = pool.acquire("user-A")
    assert pool.release(first, status_code=429, tried={0}) is ReleaseOutcome.ROTATED

    _, second = pool.acquire("user-A", exclude={0})
    assert second.key_index == 1
    assert pool.release(second, status_code=429, tried={0, 1}) is ReleaseOutcome.MUTED

    assert pool._keys[0].cooldown_until == 0.0
    assert pool._keys[1].cooldown_until == pytest.approx(1000.0 + MUTE)


def _refused(pool: KeyPool, caller: str, status_code: int) -> ReleaseOutcome:
    """Walk one request of *caller* that every key refuses, as the adapter's loop does."""
    tried: set[int] = set()
    outcome = ReleaseOutcome.ROTATED
    while outcome is ReleaseOutcome.ROTATED:
        _, lease = pool.acquire(caller, exclude=tried, caller=caller)
        tried.add(lease.key_index)
        outcome = pool.release(lease, status_code=status_code, tried=tried)
    return outcome


@pytest.mark.parametrize("keys", [["k0"], ["k0", "k1"]], ids=["one-key", "two-keys"])
@pytest.mark.parametrize("status_code", [402, 403])
def test_refusals_only_one_caller_has_met_mute_the_keys_for_it_alone(
    monkeypatch, status_code, keys
):
    """Its requests may be at fault, so everyone else keeps the keys.

    The keys may be at fault too, so it leaves them after as many requests as for a
    rate limit.
    """
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])
    pool = KeyPool(keys=keys, provider_label="test")
    limited = KeyPool(keys=keys, provider_label="test")

    while limited.can_serve_role(caller="alice"):
        assert pool.can_serve_role(caller="alice")
        assert _refused(pool, "alice", status_code) is _refused(limited, "alice", 429)
    assert not pool.can_serve_role(caller="alice")
    with pytest.raises(KeyPoolExhausted):
        pool.acquire("alice", caller="alice")

    assert all(pool.is_key_usable_now(key) for key in keys)
    pool.acquire("bob", caller="bob")

    fake_now[0] += MUTE
    assert pool.can_serve_role(caller="alice")


def test_a_key_that_serves_someone_is_open_again_to_the_caller_it_refused():
    """Then the refusals were about that caller's requests, and its next one may be fine."""
    pool = KeyPool(keys=["k0"], provider_label="test")
    while pool.can_serve_role(caller="alice"):
        _refused(pool, "alice", 403)

    _, lease = pool.acquire("bob", caller="bob")
    pool.release(lease, status_code=200)

    assert pool.can_serve_role(caller="alice")


@pytest.mark.parametrize("status_code", [402, 403])
def test_a_second_callers_refusal_mutes_the_keys(status_code):
    """Then the keys are at fault, and every further refusal counts, whoever meets it."""
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")

    _refused(pool, "alice", status_code)
    assert pool.is_key_usable_now("k1")
    assert _refused(pool, "bob", status_code) is ReleaseOutcome.MUTED
    assert not pool.is_key_usable_now("k1")

    # k0 is the last one left, so it has its free passes first.
    outcomes = []
    while pool.is_key_usable_now("k0"):
        _, lease = pool.acquire("alice", caller="alice")
        outcomes.append(pool.release(lease, status_code=status_code, tried={0}))
    assert outcomes == [ReleaseOutcome.PROPAGATE, ReleaseOutcome.MUTED]


def test_a_served_request_forgets_who_was_refused():
    """Two callers refused far apart, each for its own request, say nothing about the key."""
    pool = KeyPool(keys=["k0"], provider_label="test")

    for caller in ("alice", "bob"):
        _refused(pool, caller, 403)
        assert pool._keys[0].consecutive_failures == 0
        _, lease = pool.acquire("carol", caller="carol")
        pool.release(lease, status_code=200)


@pytest.mark.parametrize("status_code", [401, 429])
def test_a_rejected_or_rate_limited_key_is_muted_whoever_meets_it(status_code):
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")

    assert _refused(pool, "alice", status_code) is ReleaseOutcome.MUTED


def test_acquire_skips_tried_keys(monkeypatch):
    """``exclude`` advances a rotation loop past keys that are usable but spent."""
    pool = KeyPool(keys=["k0", "k1", "k2"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    assert pool.acquire("user-A", exclude=set())[0] == "k0"
    assert pool.acquire("user-A", exclude={0})[0] == "k1"
    assert pool.acquire("user-A", exclude={0, 1})[0] == "k2"

    # Exclusion is per call and never persisted: another caller still starts at
    # the earliest key, because nothing about k0 was muted.
    assert pool.acquire("user-B")[0] == "k0"


@pytest.mark.parametrize(
    ("role", "exclude"),
    [(None, ()), ("free", {0, 1})],
    ids=["unrestricted", "free-after-trying-both"],
)
def test_a_pool_whose_keys_were_all_removed_is_empty_for_everyone(role, exclude):
    """No key left at all is ``KeyPoolEmpty``, whatever the caller's role or exclusions.

    What an administrator deleting or disabling the provider's last key leaves
    behind. No cooldown ends it and no tier change helps, so it must not read as
    the muted or reserved pool the surfaces answer 429 for. Still a
    ``KeyPoolExhausted``, so fallback and the parent's handlers keep working.
    """
    pool = KeyPool(
        keys=["shared", "reserved"], provider_label="test", min_roles={"reserved": "pro"}
    )
    pool.remove_key("shared")
    pool.remove_key("reserved")

    with pytest.raises(KeyPoolEmpty) as excinfo:
        pool.acquire("user-A", role=role, exclude=exclude)
    assert isinstance(excinfo.value, KeyPoolExhausted)
    assert not isinstance(excinfo.value, KeyPoolRoleRestricted)
    assert str(excinfo.value) == (
        "No API key is left for this route (provider 'test'): add or re-enable one in "
        "Admin → Routing → Providers. A route pinned to one key takes only that key: "
        "re-enable it, or set another key on the route in Admin → Routing → Routes"
    )

    # A key added afterwards serves at once: nothing about the refusals lingers.
    pool.add_key("added")
    assert pool.acquire("user-A", role=role)[0] == "added"


def test_only_a_pool_with_no_key_left_is_empty():
    """Keys the pool still holds keep their own refusals, in their own order.

    Tried by this request, reserved above the caller, muted: each is answered
    as before even beside a removed slot, because each is about keys that come
    back (a muted pool stays a 429, issue #1440). Only removing the last key
    makes the pool empty, and then for everyone.
    """
    pool = KeyPool(
        keys=["removed", "shared", "reserved"],
        provider_label="test",
        min_roles={"reserved": "pro"},
    )
    pool.remove_key("removed")

    with pytest.raises(KeyPoolExhausted) as tried:
        pool.acquire("user-A", role="free", exclude={1})
    assert type(tried.value) is KeyPoolExhausted
    assert "already tried by this request" in str(tried.value)

    pool._keys[1].cooldown_until = float("inf")
    with pytest.raises(KeyPoolRoleRestricted):
        pool.acquire("user-B", role="free")

    pool._keys[2].cooldown_until = float("inf")
    with pytest.raises(KeyPoolExhausted) as muted:
        pool.acquire("user-C", role="free")
    assert type(muted.value) is KeyPoolExhausted
    assert "muted or reserved for a higher tier" in str(muted.value)

    pool.remove_key("shared")
    pool.remove_key("reserved")
    with pytest.raises(KeyPoolEmpty):
        pool.acquire("user-D", role="free")


def test_rotation_repoints_affinity_onto_the_key_that_served(monkeypatch):
    """Rotating rebinds the caller, so its next request skips the failed key.

    The failing key is left selectable on purpose, so without this a repeat
    caller would pay a wasted upstream round trip on every request.
    """
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    _, lease = pool.acquire("user-A")
    assert pool.release(lease, status_code=429, tried={0}) is ReleaseOutcome.ROTATED
    assert pool.acquire("user-A", exclude={0})[0] == "k1"

    # Next request from the same caller: no exclusions, and it still lands on k1.
    assert pool.acquire("user-A")[0] == "k1"


def test_total_outage_converges_on_a_fully_muted_pool(monkeypatch):
    """Every key dead: each request mutes the one it runs out of alternatives on.

    Rotation-first slows the walk to exhaustion but must not prevent it — a pool
    that never exhausts would never raise ``KeyPoolExhausted``, and the endpoint
    breaker would never see the endpoint fail as a whole.
    """
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    def one_request() -> None:
        """Walk the keys the way the adapter's rotation loop does."""
        tried: set[int] = set()
        for _ in range(pool.size()):
            try:
                _, lease = pool.acquire("user-A", exclude=tried)
            except KeyPoolExhausted:
                return
            tried.add(lease.key_index)
            if pool.release(lease, status_code=429, tried=tried) is ReleaseOutcome.PROPAGATE:
                return

    # k1 mutes on the first request (k0 was rotated past), then k0 spends its
    # sole-key free passes before muting too.
    for _ in range(pool.SOLE_KEY_BACKOFF_THRESHOLD + 1):
        one_request()

    assert pool._keys[0].cooldown_until > fake_now[0]
    assert pool._keys[1].cooldown_until > fake_now[0]
    with pytest.raises(KeyPoolExhausted):
        pool.acquire("user-B")


def test_affinity_cap_and_overwrite_preserve_expiry_order(monkeypatch):
    pool = KeyPool(keys=["k0", "k1"], provider_label="test")
    monkeypatch.setattr(pool, "MAX_AFFINITY_ENTRIES", 3)
    fake_now = [1000.0]
    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", lambda: fake_now[0])

    pool.acquire("u1", role="free")
    fake_now[0] += 10.0
    pool.acquire("u2", role="free")
    fake_now[0] += 10.0
    pool.acquire("u3", role="free")

    # Overwriting u1 in acquire_with (role mismatch drops bound) must move u1 to the tail
    # so u2 becomes the oldest entry both for LRU capping and head-based TTL sweeping.
    fake_now[0] += 10.0
    result = pool.acquire_with("u1", lambda _k: "ok", role="pro")
    assert result is not None

    pool.acquire("u4", role="free")
    assert list(pool._affinity) == ["u3", "u1", "u4"]

    # Advance past u3's expiry (1020 + 300 = 1320) while u1/u4 remain live (1330).
    fake_now[0] = 1325.0
    pool.acquire("u5", role="free")
    assert "u3" not in pool._affinity
    assert list(pool._affinity) == ["u1", "u4", "u5"]


def test_affinity_clock_sampled_under_lock_and_sweep_does_not_full_scan(monkeypatch):
    """Both acquire paths sample monotonic time under the lock and sweep only from the head."""
    from collections import OrderedDict

    pool = KeyPool(keys=["k0"], provider_label="test")
    fake_now = [1000.0]
    sampled_under_lock: list[bool] = []

    def locked_monotonic() -> float:
        sampled_under_lock.append(pool._lock.locked())
        return fake_now[0]

    monkeypatch.setattr("serving.adapters.key_pool.time.monotonic", locked_monotonic)
    pool.acquire("u0")
    pool.acquire_with("u1", lambda _k: "ok")
    assert sampled_under_lock == [True, True]

    # Spy on _affinity.items() iteration steps over many entries to confirm O(1) head peeking.
    iter_steps = 0

    class _CountingOrderedDict(OrderedDict):
        def items(self):
            def _gen():
                nonlocal iter_steps
                for item in super(_CountingOrderedDict, self).items():
                    iter_steps += 1
                    yield item

            return _gen()

    pool._affinity = _CountingOrderedDict(pool._affinity)
    for i in range(2, 1500):
        pool.acquire(f"user-{i}")
    assert pool.affinity_count() == 1500
    # Each acquire peeks only the single live head entry (1 step per call, never O(N)).
    assert iter_steps == 1498
