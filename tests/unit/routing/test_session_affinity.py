from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import pytest

from routing.endpoints import endpoint_id_for_adapter
from routing.protocols import RoutingRequestOptions
from routing.routers import (
    AFFINITY_MAX_AGE_SECONDS,
    AFFINITY_SWEEP_THRESHOLD,
    AFFINITY_TTL_SECONDS,
    FixedRouter,
    _Affinity,
)
from serving.adapters.base import BaseAdapter, ModelConfig

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _cfg(mid: str, provider: str = "p", base_url: str = "http://test") -> ModelConfig:
    return ModelConfig(
        id=mid,
        name=mid,
        provider=provider,
        base_url=base_url,
        context_length=8192,
        max_output_length=4096,
    )


class _EchoAdapter(BaseAdapter):
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        yield self.format_stream_chunk(model=self.config.id, content="ok")


@pytest.mark.unit
def test_maybe_sweep_above_threshold_drops_expired():
    r = FixedRouter()
    now = time.monotonic()
    for i in range(AFFINITY_SWEEP_THRESHOLD + 1):
        r._affinity[(f"u{i}", "m")] = _Affinity(
            endpoint_id="p:host:1",
            expires_at=now + (60 if i % 2 == 0 else -1),
        )
    with r._lock:
        r._maybe_sweep_affinity_locked(now)
    expired = [k for k, a in r._affinity.items() if a.expires_at < now]
    assert expired == []


@pytest.mark.unit
def test_busy_pin_is_redrawn_once_it_reaches_max_age():
    """A caller that never pauses is re-drawn by weight once its pin is a day old.

    The sliding TTL alone would keep it wherever a failover or backlog re-pick
    last moved it, whatever the weights say. The clock is monotonic, so the pin
    is aged rather than slept through: moving only ``created_at`` back stands in
    for a day of renewals, which would have kept ``expires_at`` current.
    """
    r = FixedRouter()
    heavy = _EchoAdapter(_cfg("m", provider="HEAVY", base_url="http://HEAVY"))
    light = _EchoAdapter(_cfg("m", provider="LIGHT", base_url="http://LIGHT"))
    r.register_route("m", [(heavy, 1.0), (light, 1e-9)])

    r._record_affinity_and_return("m", light, "u1")
    pin = r._affinity[("u1", "m")]
    pin.created_at -= AFFINITY_MAX_AGE_SECONDS - 10

    # Ten seconds of life left: honored, but the renewal stops at the cap.
    assert r._select_adapter("m", affinity_key="u1") is light
    assert pin.expires_at == pin.created_at + AFFINITY_MAX_AGE_SECONDS

    # Eleven seconds later the cap has passed, however busy the caller stayed.
    pin.created_at -= 11
    pin.expires_at -= 11
    assert r._select_adapter("m", affinity_key="u1") is heavy
    fresh = r._affinity[("u1", "m")]
    assert fresh is not pin
    assert fresh.endpoint_id == endpoint_id_for_adapter(heavy)
    assert fresh.expires_at > time.monotonic()


@pytest.mark.unit
def test_max_age_zero_turns_the_cap_off(monkeypatch):
    import routing.routers as rr

    monkeypatch.setattr(rr, "AFFINITY_MAX_AGE_SECONDS", 0.0)
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A"))
    r.register_route("m", [(a, 1.0)])

    r._record_affinity_and_return("m", a, "u1")
    pin = r._affinity[("u1", "m")]
    pin.created_at -= 10 * 86400  # kept busy for ten days
    before = time.monotonic()
    assert r._select_adapter("m", affinity_key="u1") is a
    assert pin.expires_at >= before + AFFINITY_TTL_SECONDS


@pytest.mark.unit
def test_pinned_endpoint_disabled_drops_entry():
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    b = _EchoAdapter(_cfg("m", provider="B", base_url="http://B"))
    r.register_route("m", [(a, 0.5), (b, 0.5)])

    r._affinity[("u1", "m")] = _Affinity(
        endpoint_id="GHOST",
        expires_at=time.monotonic() + 60,
    )
    chosen = r._select_adapter("m", affinity_key="u1")
    assert chosen in {a, b}
    assert r._affinity[("u1", "m")].endpoint_id != "GHOST"


@pytest.mark.unit
def test_disabled_via_env(monkeypatch):
    """When AFFINITY_ENABLED is False, no entries are written or read."""
    import routing.routers as rr

    monkeypatch.setattr(rr, "AFFINITY_ENABLED", False)
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A"))
    r.register_route("m", [(a, 1.0)])
    r._select_adapter("m", affinity_key="u1")
    assert r._affinity == {}


@pytest.mark.unit
def test_concurrent_acquires_yield_one_entry():
    import threading

    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A"))
    b = _EchoAdapter(_cfg("m", provider="B"))
    r.register_route("m", [(a, 0.5), (b, 0.5)])

    chosen: list[BaseAdapter] = []
    barrier = threading.Barrier(20)

    def _worker() -> None:
        barrier.wait()
        sel = r._select_adapter("m", affinity_key="u_race")
        if sel is not None:
            chosen.append(sel)

    threads = [threading.Thread(target=_worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Exactly one entry survives; all picks are valid adapters.
    assert ("u_race", "m") in r._affinity
    assert all(c in {a, b} for c in chosen)


@pytest.mark.unit
def test_affinity_cap_evicts_least_recently_used_entry(monkeypatch):
    import routing.routers as rr

    monkeypatch.setattr(rr, "AFFINITY_MAX_ENTRIES", 3)
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    r.register_route("m", [(a, 1.0)])

    r._record_affinity_and_return("m", a, "u1")
    r._record_affinity_and_return("m", a, "u2")
    r._record_affinity_and_return("m", a, "u3")

    # Touch u1 via _select_adapter so it moves to the MRU tail; u2 is now LRU.
    assert r._select_adapter("m", affinity_key="u1") is a

    r._record_affinity_and_return("m", a, "u4")
    assert set(r._affinity) == {("u1", "m"), ("u3", "m"), ("u4", "m")}


@pytest.mark.unit
def test_max_age_capped_expired_pin_is_reclaimed_before_evicting_live_pin(monkeypatch):
    """An expired max-age pin near the LRU tail must be reclaimed before evicting any live pin."""
    import routing.routers as rr

    fake_now = [100_000.0]
    monkeypatch.setattr(rr.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(rr, "AFFINITY_MAX_ENTRIES", 4)
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    r.register_route("m", [(a, 1.0)])

    for uid in ("u1", "u2", "u3", "u4"):
        r._record_affinity_and_return("m", a, uid)

    # Age u1 to 10 seconds before AFFINITY_MAX_AGE_SECONDS and renew it so it moves to the tail.
    r._affinity[("u1", "m")].created_at = fake_now[0] - (rr.AFFINITY_MAX_AGE_SECONDS - 10.0)
    assert r._select_adapter("m", affinity_key="u1") is a
    assert list(r._affinity)[-1] == ("u1", "m")

    # Advance past u1's capped expiry (15s < 60s sweep interval and < 300s TTL for u2..u4).
    fake_now[0] += 15.0
    r._record_affinity_and_return("m", a, "u5")

    # Expired u1 was reclaimed; live u2..u4 were NOT evicted.
    assert set(r._affinity) == {("u2", "m"), ("u3", "m"), ("u4", "m"), ("u5", "m")}


@pytest.mark.unit
def test_hot_reloaded_shorter_max_age_reclaims_new_expired_pin_before_live_eviction(monkeypatch):
    """Lowering AFFINITY_MAX_AGE_SECONDS at runtime must still index shorter-lived new pins."""
    import routing.routers as rr

    fake_now = [1000.0]
    monkeypatch.setattr(rr.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(rr, "AFFINITY_MAX_ENTRIES", 5)
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    r.register_route("m", [(a, 1.0)])

    for uid in ("u1", "u2", "u3", "u4"):
        r._record_affinity_and_return("m", a, uid)

    # Hot-reload max-age from 24h down to 10s, then fill to the 5-entry cap.
    monkeypatch.setattr(rr, "AFFINITY_MAX_AGE_SECONDS", 10.0)
    r._record_affinity_and_return("m", a, "u_short")
    assert len(r._affinity) == 5

    # 11s later: u_short has expired while u1..u4 still have ~289s of TTL remaining.
    fake_now[0] += 11.0
    r._record_affinity_and_return("m", a, "u_new")

    assert ("u_short", "m") not in r._affinity
    assert set(r._affinity) == {("u1", "m"), ("u2", "m"), ("u3", "m"), ("u4", "m"), ("u_new", "m")}


@pytest.mark.unit
def test_early_expiry_heap_is_compacted_under_drop_churn(monkeypatch):
    """Dropping short-max-age pins repeatedly must not let stale heap entries grow unboundedly."""
    import routing.routers as rr

    fake_now = [1000.0]
    monkeypatch.setattr(rr.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(rr, "AFFINITY_MAX_AGE_SECONDS", 60.0)
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    r.register_route("m", [(a, 1.0)])

    # Case 1: full churn leaving zero active pins clears the heap completely.
    for i in range(5000):
        uid = f"ephemeral-{i}"
        r._record_affinity_and_return("m", a, uid)
        assert r._select_adapter("m", affinity_key=uid) is a
        r._drop_affinity("m", "A", affinity_key=uid)

    assert len(r._affinity) == 0
    assert len(r._early_affinity_tracked) == 0
    assert len(r._early_affinity_expiries) == 0

    # Case 2: churn alongside persistent live short-max-age pins stays bounded by compaction.
    for i in range(10):
        r._record_affinity_and_return("m", a, f"keep-{i}")
    for i in range(5000):
        uid = f"churn-{i}"
        r._record_affinity_and_return("m", a, uid)
        r._drop_affinity("m", "A", affinity_key=uid)

    assert len(r._early_affinity_tracked) == 10
    assert len(r._early_affinity_expiries) <= r._EARLY_EXPIRY_COMPACT_MIN


@pytest.mark.unit
def test_affinity_writes_above_threshold_avoid_per_request_full_scan(monkeypatch):
    import routing.routers as rr

    fake_now = [1000.0]
    monkeypatch.setattr(rr.time, "monotonic", lambda: fake_now[0])
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))

    for i in range(rr.AFFINITY_SWEEP_THRESHOLD + 1):
        r._record_affinity_and_return("m", a, f"u{i}")
    first_sweep = r._last_affinity_sweep
    assert first_sweep == 1000.0

    # Subsequent writes within the sweep interval must not trigger another full scan.
    fake_now[0] += 1.0
    for i in range(rr.AFFINITY_SWEEP_THRESHOLD + 1, 5000):
        r._record_affinity_and_return("m", a, f"u{i}")
    assert len(r._affinity) == 5000
    assert r._last_affinity_sweep == first_sweep

    # An out-of-order entry is reclaimed once the sweep interval passes.
    r._affinity[("u4999", "m")].expires_at = fake_now[0] - 1.0
    fake_now[0] += rr.AFFINITY_SWEEP_INTERVAL_SECONDS + 1.0
    r._record_affinity_and_return("m", a, "u_trigger")
    assert ("u4999", "m") not in r._affinity
    assert ("u_trigger", "m") in r._affinity
    assert r._last_affinity_sweep == fake_now[0]


class _FailAdapter(_EchoAdapter):
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        raise ConnectionResetError("down")

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        raise ConnectionResetError("down")
        yield ""


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("pinned", ["A", "B"])
async def test_only_the_pinned_endpoints_failure_drops_the_pin(stream: bool, pinned: str):
    """A pin passed over for backlog survives its substitute failing."""
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    b = _FailAdapter(_cfg("m", provider="B", base_url="http://B"))
    r.register_route("m", [(a, 0.5), (b, 0.5)])
    r._affinity[("u1", "m")] = _Affinity(endpoint_id=pinned, expires_at=time.monotonic() + 300)
    if pinned == "A":
        r.prefill_load.acquire("A", 10_000_000, affinity_key="other")
        # The substitute is the only endpoint left to draw.
        r._weighted_draw = lambda model_id, allowed, **_: b

    messages = [{"role": "user", "content": "hi"}]
    options = RoutingRequestOptions(affinity_key="u1")
    if stream:
        assert [
            chunk
            async for chunk in r.stream_chat_completion("m", messages, routing_options=options)
        ]
    else:
        assert (await r.chat_completion("m", messages, routing_options=options))["_routing"][
            "endpoint_id"
        ] == "A"

    pin = r._affinity.get(("u1", "m"))
    assert (pin.endpoint_id if pin else None) == ("A" if pinned == "A" else None)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("false", False),
        ("off", False),
        ("no", False),
        ("0", False),
        ("FALSE", False),
        (" off ", False),
        ("n", False),
        ("f", False),
        ("true", True),
        ("on", True),
        ("yes", True),
        ("1", True),
        (None, True),
    ],
)
def test_routing_affinity_enabled_flag_parsing(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: bool
) -> None:
    """Boolean flag parsing handles word forms in both lookup and standalone env loading."""
    from routing import routers as rr

    lookup_settings = rr.load_affinity_settings_from_lookup({"ROUTING_AFFINITY_ENABLED": raw}.get)
    assert lookup_settings.enabled is expected

    if raw is None:
        monkeypatch.delenv("ROUTING_AFFINITY_ENABLED", raising=False)
    else:
        monkeypatch.setenv("ROUTING_AFFINITY_ENABLED", raw)
    env_settings = rr._load_affinity_settings_from_env()
    assert env_settings.enabled is expected
